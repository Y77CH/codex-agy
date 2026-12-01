//! Native lifecycle adapter for the separately installed AGY service.
//! GPT inference, credentials, tools and compaction never pass through this adapter.
use std::collections::HashMap;
use std::sync::Arc;
use std::time::Duration;

use codex_mcp::McpServerKey;
use codex_protocol::ResponseItemId;
use codex_protocol::approvals::ElicitationRequest;
use codex_protocol::approvals::ExecApprovalKind;
use codex_protocol::config_types::ApprovalsReviewer;
use codex_protocol::error::CodexErr;
use codex_protocol::error::CodexErrorDetails;
use codex_protocol::error::Result;
use codex_protocol::items::AgentMessageContent;
use codex_protocol::items::AgentMessageItem;
use codex_protocol::items::McpToolCallItem;
use codex_protocol::items::ModelInvocationContext;
use codex_protocol::items::TurnItem;
use codex_protocol::mcp_approval_meta as approval_meta;
use codex_protocol::models::ContentItem;
use codex_protocol::models::ImageReference;
use codex_protocol::models::MessagePhase;
use codex_protocol::models::ResponseItem;
use codex_protocol::protocol::AgentMessageContentDeltaEvent;
use codex_protocol::protocol::AskForApproval;
use codex_protocol::protocol::EventMsg;
use codex_protocol::protocol::ReviewDecision;
use codex_protocol::protocol::SandboxPolicy;
use codex_protocol::protocol::WarningEvent;
use codex_protocol::request_user_input::RequestUserInputArgs;
use codex_protocol::request_user_input::RequestUserInputQuestion;
use codex_protocol::request_user_input::RequestUserInputQuestionOption;
use codex_rmcp_client::ElicitationAction;
use codex_thread_store::PersistContext;
use serde_json::Value;
use serde_json::json;
use tokio::io::AsyncBufReadExt;
use tokio::io::AsyncReadExt;
use tokio::io::AsyncWriteExt;
use tokio::io::BufReader;
use tokio_util::sync::CancellationToken;

use crate::session::TurnInput;
use crate::session::session::Session;
use crate::session::turn::run_hooks_and_record_inputs;
use crate::session::turn_context::TurnContext;

const MAX_FRAME: u64 = 16 * 1024 * 1024;

pub(crate) fn enabled() -> bool {
    std::env::var_os("CODEX_AGY_SOCKET").is_some()
}
pub(crate) fn is_model(model: &str) -> bool {
    matches!(model, "agy-gemini-neon" | "agy-gemini-carbon")
}
// Preserve raw events in bridge history; expose only the tool's actual output
// in the native result card, rather than serializing the transport envelope.
fn tool_title(item: &Value) -> &str {
    item["rawInput"]["toolSummary"]
        .as_str()
        .or_else(|| item["args"]["toolSummary"].as_str())
        .filter(|s| !s.trim().is_empty())
        .or_else(|| item["name"].as_str())
        .unwrap_or("AGY tool")
}
fn tool_result(item: &Value, failed: bool) -> Value {
    let mut content = Vec::new();
    if let Some(blocks) = item["content"].as_array() {
        for block in blocks {
            if block["type"] == "content" {
                if let Some(value) = block.get("content") {
                    content.push(value.clone());
                }
            } else if block["type"] == "diff" {
                content.push(json!({"type":"text","text":format!("{}\n--- before\n{}\n+++ after\n{}",block["path"].as_str().unwrap_or(""),block["oldText"].as_str().unwrap_or(""),block["newText"].as_str().unwrap_or(""))}));
            }
        }
    }
    if content.is_empty() {
        let output = &item["rawOutput"];
        let text = output
            .as_str()
            .map(str::to_owned)
            .or_else(|| output["output"].as_str().map(str::to_owned))
            .unwrap_or_else(|| {
                if output.is_null() {
                    if failed {
                        "Tool failed".into()
                    } else {
                        "Completed".into()
                    }
                } else {
                    serde_json::to_string_pretty(output).unwrap_or_default()
                }
            });
        content.push(json!({"type":"text","text":text}));
    }
    json!({"content":content,"isError":failed})
}

fn failure(message: impl Into<String>) -> CodexErr {
    CodexErrorDetails::Fatal(message.into()).into()
}

/// One bounded request per connection. Reconnection never resubmits a prompt.
pub(crate) async fn call(method: &str, params: Value) -> Result<Value> {
    let path = std::env::var_os("CODEX_AGY_SOCKET")
        .ok_or_else(|| failure("AGY is not enabled in this Codex installation"))?;
    #[cfg(unix)]
    {
        let request =
            serde_json::to_vec(&json!({"protocol":1,"id":1,"method":method,"params":params}))?;
        if request.len() as u64 >= MAX_FRAME {
            return Err(failure("AGY request exceeds the local transport limit"));
        }
        tokio::time::timeout(Duration::from_secs(35), async {
            let mut stream = tokio::net::UnixStream::connect(path).await?;
            stream.write_all(&request).await?;
            stream.write_all(b"\n").await?;
            let mut line = String::new();
            BufReader::new(stream.take(MAX_FRAME))
                .read_line(&mut line)
                .await?;
            let reply: Value = serde_json::from_str(&line)?;
            if let Some(error) = reply.get("error") {
                return Err(failure(format!(
                    "AGY {}: {}",
                    error["code"], error["message"]
                )));
            }
            reply
                .get("result")
                .cloned()
                .ok_or_else(|| failure("AGY returned an invalid local response"))
        })
        .await
        .map_err(|_| failure("AGY control connection timed out; work was not replayed"))?
    }
    #[cfg(not(unix))]
    {
        let _ = (path, method, params);
        Err(failure(
            "This AGY host build requires a Unix execution host",
        ))
    }
}

fn image_block(url: &str) -> Result<Value> {
    let (mime, data) = url
        .strip_prefix("data:")
        .and_then(|s| s.split_once(";base64,"))
        .ok_or_else(|| {
            failure(
                "AGY requires an inline image attachment; this image was not resolved by the host",
            )
        })?;
    if !matches!(
        mime,
        "image/png" | "image/jpeg" | "image/webp" | "image/gif" | "application/octet-stream"
    ) {
        return Err(failure("Unsupported image format for AGY"));
    }
    Ok(json!({"type":"image","mimeType":mime,"data":data}))
}

fn wire_items(items: &[codex_history::ResponseItemEnvelope]) -> Vec<Value> {
    items.iter().map(|e|json!({"item":e.item,"metadata":{"history_sequence":e.metadata.as_ref().and_then(|m|m.history_sequence)}})).collect()
}

async fn attachment_block(sess: &Session, ctx: &TurnContext, file_id: &str) -> Result<Value> {
    use base64::Engine;
    let metadata = sess
        .services
        .image_store
        .resolve(codex_attachment_store::ResolveRequest {
            file_id,
            tags: HashMap::new(),
            download_url_ttl: Some(Duration::from_secs(60)),
        })
        .await
        .map_err(|e| failure(format!("Cannot resolve attached image: {e}")))?;
    let mime = metadata
        .mime_type
        .as_deref()
        .unwrap_or("application/octet-stream");
    let url = metadata
        .file_url
        .ok_or_else(|| failure("The attachment store did not provide image bytes"))?;
    const MAX_IMAGE: usize = 8 * 1024 * 1024;
    if metadata.size_bytes.is_some_and(|n| n > MAX_IMAGE as u64) {
        return Err(failure(
            "The image exceeds the AGY host's 8 MiB attachment limit",
        ));
    }
    // The authenticated native attachment store resolves the opaque ID. No
    // Codex credentials or arbitrary user-supplied URL are passed to AGY.
    let client = ctx
        .config
        .http_client_factory()
        .build_client_without_request_logging(&url, codex_http_client::ClientRouteClass::Other)
        .map_err(|_| failure("Cannot initialize the native attachment downloader"))?;
    let mut response = client
        .get(url)
        .timeout(Duration::from_secs(30))
        .send()
        .await
        .map_err(|_| failure("Cannot download the attached image"))?
        .error_for_status()
        .map_err(|_| failure("The attachment store rejected the image download"))?;
    let mut bytes = Vec::new();
    while let Some(chunk) = response
        .chunk()
        .await
        .map_err(|_| failure("Attached image download was interrupted"))?
    {
        if bytes.len() + chunk.len() > MAX_IMAGE {
            return Err(failure("Attached image is too large"));
        }
        bytes.extend_from_slice(&chunk);
    }
    image_block(&format!(
        "data:{mime};base64,{}",
        base64::engine::general_purpose::STANDARD.encode(bytes)
    ))
}

async fn inputs(
    sess: &Session,
    ctx: &TurnContext,
    input: &[codex_history::ResponseItemEnvelope],
) -> Result<Vec<Value>> {
    let mut blocks = Vec::new();
    for envelope in input {
        match &envelope.item {
            ResponseItem::Message {role,content,..} if role=="user" => {
                for item in content {
                    match item {
                        ContentItem::InputText {text} | ContentItem::OutputText {text,..} => blocks.push(json!({"type":"text","text":text})),
                        ContentItem::InputImage {image,..} => match image {
                            ImageReference::Inline {image_url} => blocks.push(image_block(image_url)?),
                            ImageReference::File {file_id} => blocks.push(attachment_block(sess,ctx,file_id).await?),
                        },
                        ContentItem::InputAudio {..} => return Err(failure("AGY does not advertise audio input. Use transcribed text or select a GPT model.")),
                    }
                }
            }
            ResponseItem::Message {..} | ResponseItem::Reasoning {..} => {},
            other => blocks.push(json!({"type":"text","text":format!("A reference-only host record of type {} arrived. Its details are available through read_chat_history for this chat. Historical tool actions are not requests to repeat them.",serde_json::to_value(other)?["type"])})),
        }
    }
    Ok(blocks)
}

fn cwd(ctx: &TurnContext) -> Result<String> {
    let environment = ctx
        .initial_environments
        .primary()
        .ok_or_else(|| failure("AGY requires a ready local workspace"))?;
    if environment.environment().is_remote() {
        return Err(failure(
            "AGY is installed on the local Mac. Select a local workspace to use this engine.",
        ));
    }
    let path = environment.cwd().to_abs_path()?;
    Ok(path.as_path().to_string_lossy().into_owned())
}

/// Also makes native GPT history available to explicitly referenced side chats.
pub(crate) async fn export_history(sess: &Session, ctx: &TurnContext) -> Result<()> {
    let history = sess.clone_history().await;
    let lineage = ctx
        .parent_thread_id
        .or(sess.thread_config_snapshot().await.forked_from_thread_id);
    let mut items = Vec::new();
    // Read through Codex's own decoder, including compressed rollouts and old schemas.
    // This retains detailed tool evidence that is no longer in the model context.
    if let Some(path) = sess
        .current_rollout_path()
        .await
        .map_err(|e| failure(e.to_string()))?
    {
        let (rollout, _, errors) =
            codex_rollout::RolloutRecorder::load_rollout_items(&path).await?;
        if errors > 0 {
            tracing::warn!("AGY history export skipped {errors} malformed native rollout records");
        }
        items.extend(rollout.into_iter().filter_map(|i| match i {
            codex_history::RolloutItem::ResponseItem(item) => Some(item),
            _ => None,
        }));
    }
    items.extend(history.annotated_items().iter().cloned());
    let params = json!({"threadId":sess.thread_id.to_string(),"cwd":cwd(ctx)?,
        "parentId":lineage.map(|id| id.to_string()),"sideChat":lineage.is_some(),
        "items":[]});
    call("history.import", params.clone()).await?;
    for chunk in items.chunks(32) {
        let mut page = params.clone();
        page["items"] = json!(wire_items(chunk));
        call("history.import", page).await?;
    }
    Ok(())
}

/// Do not let a model switch conceal work still running in the other engine.
pub(crate) async fn before_gpt(sess: &Session, ctx: &TurnContext) -> Result<()> {
    if !enabled() {
        return Ok(());
    }
    let socket = std::env::var_os("CODEX_AGY_SOCKET")
        .map(std::path::PathBuf::from)
        .expect("enabled AGY socket");
    if socket.parent().is_some_and(|p| {
        p.join("route-guards")
            .join(sess.thread_id.to_string())
            .exists()
    }) {
        ensure_settled(sess, ctx).await?;
    }
    // A service outage must not break unrelated GPT chats.
    if let Err(error) = export_history(sess, ctx).await {
        tracing::warn!("AGY history mirror unavailable: {error}");
    }
    Ok(())
}

async fn ensure_settled(sess: &Session, ctx: &TurnContext) -> Result<()> {
    let state = call(
        "chat.status",
        json!({"threadId":sess.thread_id.to_string()}),
    )
    .await?;
    if matches!(
        state["status"].as_str(),
        Some("idle" | "completed" | "failed" | "interrupted")
    ) {
        return Ok(());
    }
    if state["status"] == "uncertain" {
        let id = "agy_recovery";
        let accepted=sess.request_user_input(ctx,format!("agy-recovery-{}",ctx.sub_id),RequestUserInputArgs {
            is_blocking:true,auto_resolution_ms:None,questions:vec![RequestUserInputQuestion {
                id:id.into(),header:"AGY recovery".into(),is_other:false,is_secret:false,
                question:"The previous AGY operation lost its connection before confirming its outcome. Check its transcript and any affected files or services. Have you checked the result and decided it is safe to send your new message? The previous request will not be resubmitted.".into(),
                options:Some(vec![RequestUserInputQuestionOption {label:"Keep this chat stopped".into(),description:"Leave the uncertain operation unresolved.".into()},
                    RequestUserInputQuestionOption {label:"I've checked; continue".into(),description:"Acknowledge the unknown outcome and send only the new request.".into()}]),
            }],
        }).await;
        if accepted
            .and_then(|r| r.response.answers.get(id).cloned())
            .is_some_and(|a| a.answers == vec!["I've checked; continue"])
        {
            call(
                "turn.resolveUncertain",
                json!({"turnId":state["turnId"],"acknowledgeNoReplay":true}),
            )
            .await?;
            return Ok(());
        }
        return Err(CodexErrorDetails::TurnAborted.into());
    }
    Err(failure(format!(
        "AGY work is still {}. Wait for it to finish or cancel its active turn before starting another engine.",
        state["status"]
    )))
}

fn assistant(id: &str, text: &str) -> TurnItem {
    TurnItem::AgentMessage(AgentMessageItem {
        id: id.into(),
        content: vec![AgentMessageContent::Text { text: text.into() }],
        phase: Some(MessagePhase::FinalAnswer),
        moderation: None,
        memory_citation: None,
        delivery: None,
        questions: None,
    })
}

struct NativePassSeen;

/// Translate the selected permission preset, never just the approval policy.
/// AGY owns enforcement; this does not reproduce Codex's sandbox inside AGY.
fn permission_mode(ctx: &TurnContext) -> Result<&'static str> {
    let policy = ctx.approval_policy();
    let profile = ctx.permission_profile();
    let workspace = cwd(ctx)?;
    if ctx.initial_environments.has_full_access(policy, &profile) {
        return Ok("full");
    }
    let active = ctx
        .initial_environments
        .primary()
        .and_then(|env| env.active_permission_profile())
        .or_else(|| ctx.config.permissions.active_permission_profile());
    let named_custom = active.is_some_and(|p| p.id != ":workspace" || p.extends.is_some());
    if policy != AskForApproval::OnRequest
        || named_custom
        || !matches!(
            profile.to_legacy_sandbox_policy(std::path::Path::new(&workspace)),
            Ok(SandboxPolicy::WorkspaceWrite { .. })
        )
    {
        return Err(failure(
            "AGY supports Ask for approval, Approve for me, and Full access. This custom or read-only permission profile cannot be translated; no AGY request was dispatched.",
        ));
    }
    Ok(match ctx.config.approvals_reviewer {
        ApprovalsReviewer::User => "ask",
        ApprovalsReviewer::AutoReview => "auto",
    })
}

fn approval_command(tool: &Value) -> Option<&str> {
    if tool["kind"] != "execute" {
        return None;
    }
    let input = &tool["rawInput"];
    let native = input["CommandLine"].as_str();
    let legacy = input["command"].as_str();
    if native.zip(legacy).is_some_and(|(a, b)| a != b) {
        return None;
    }
    native
        .or(legacy)
        .filter(|command| !command.trim().is_empty())
}

/// External tool permissions use the same native elicitation as Codex MCP tools.
/// Only an exact allow-once/deny-once pair fits its simple approval buttons.
/// Other backend scopes remain explicit choices in a native form.
async fn tool_approval(
    sess: &Session,
    ctx: &TurnContext,
    id: &str,
    request: &Value,
    options: &[Value],
) -> String {
    let once = options.iter().find(|o| o["kind"] == "allow_once");
    let reject = options.iter().find(|o| o["kind"] == "reject_once");
    let simple = options.len() == 2 && once.is_some() && reject.is_some();
    let tool = &request["toolCall"];
    let title = tool["title"].as_str().unwrap_or("AGY tool action");
    let name = tool["name"]
        .as_str()
        .unwrap_or_else(|| title.strip_prefix("Run ").unwrap_or(title));
    let params = tool.get("rawInput").cloned().unwrap_or(json!({}));
    let mut meta = json!({
        approval_meta::APPROVALS_REVIEWER_KEY: "user",
        approval_meta::REQUIRES_USER_INPUT_KEY: true,
        approval_meta::TOOL_NAME_KEY: name,
        approval_meta::TOOL_TITLE_KEY: title,
        approval_meta::TOOL_DESCRIPTION_KEY: "Antigravity owns execution and enforces this permission decision.",
        approval_meta::TOOL_PARAMS_KEY: params,
    });
    let schema = if simple {
        meta[approval_meta::APPROVAL_KIND_KEY] = json!(approval_meta::APPROVAL_KIND_MCP_TOOL_CALL);
        json!({"type":"object","properties":{}})
    } else {
        json!({"type":"object","properties":{"choice":{
            "title":"Antigravity permission", "type":"string",
            "oneOf":options.iter().map(|o|json!({
                "const":o["optionId"],
                "title":format!("{} ({})",o["name"].as_str().unwrap_or("Permission choice"),o["kind"].as_str().unwrap_or("as described"))
            })).collect::<Vec<_>>()
        }},"required":["choice"]})
    };
    let response = sess
        .request_mcp_server_elicitation(
            ctx,
            McpServerKey::unscoped("antigravity"),
            rmcp::model::RequestId::String(id.to_owned().into()),
            ElicitationRequest::Form {
                meta: Some(meta),
                message: if simple {
                    format!("Allow Antigravity to {title}?")
                } else {
                    format!("Antigravity requests permission: {title}\n{params}")
                },
                requested_schema: schema,
            },
        )
        .await;
    let Some(response) = response else {
        return "__cancel__".into();
    };
    // The native UI must not silently widen an AGY one-time decision into a
    // remembered permission. Wider scopes require the exact backend option ID.
    if response
        .meta
        .as_ref()
        .and_then(|m| m.get(approval_meta::PERSIST_KEY))
        .is_some()
    {
        return "__cancel__".into();
    }
    let choice = match response.action {
        ElicitationAction::Accept if simple => once.and_then(|o| o["optionId"].as_str()),
        ElicitationAction::Accept => response
            .content
            .as_ref()
            .and_then(|c| c["choice"].as_str())
            .filter(|choice| {
                options
                    .iter()
                    .any(|o| o["optionId"].as_str() == Some(*choice))
            }),
        ElicitationAction::Decline => reject.and_then(|o| o["optionId"].as_str()),
        _ => None,
    };
    choice.unwrap_or("__cancel__").to_owned()
}

async fn approval_state_changed(payload: &Value) -> Result<()> {
    loop {
        tokio::time::sleep(Duration::from_secs(1)).await;
        let state = call(
            "approval.status",
            json!({"approvalId":payload["approvalId"]}),
        )
        .await?;
        if state["status"] != "pending" {
            return Ok(());
        }
    }
}

async fn approval(sess: &Session, ctx: &TurnContext, payload: &Value) -> Result<()> {
    let id = payload["approvalId"]
        .as_str()
        .ok_or_else(|| failure("Invalid AGY approval ID"))?;
    if call("approval.status", json!({"approvalId":id})).await?["status"] != "pending" {
        return Ok(());
    }
    let request = &payload["request"];
    let options = request["options"]
        .as_array()
        .ok_or_else(|| failure("Invalid AGY approval choices"))?;
    let once = options.iter().find(|o| o["kind"] == "allow_once");
    let reject = options.iter().find(|o| o["kind"] == "reject_once");
    let command = approval_command(&request["toolCall"]);
    let choice = if let (Some(command), Some(once), Some(reject)) = (command, once, reject)
        && options.len() == 2
    {
        let env = ctx
            .initial_environments
            .primary()
            .ok_or_else(|| failure("Missing approval workspace"))?;
        let decision = sess.request_command_approval(ctx,ExecApprovalKind::HumanCommand,
            ModelInvocationContext {model_slug:ctx.model_info().slug.clone(),reasoning_effort:ctx.effective_reasoning_effort().map(|v|v.to_string())},
            id.into(),None,Some(id.into()),None,vec![command.into()],env.cwd().clone(),
            Some("Antigravity requests permission. Antigravity owns execution and enforces this decision.".into()),
            None,None,None,Some(vec![ReviewDecision::Approved,ReviewDecision::Denied {rejection:String::new()},ReviewDecision::Abort]),None).await;
        match decision {
            ReviewDecision::Approved => once["optionId"].as_str(),
            ReviewDecision::Denied { .. } => reject["optionId"].as_str(),
            _ => None,
        }
        .unwrap_or("__cancel__")
        .to_owned()
    } else {
        tool_approval(sess, ctx, id, request, options).await
    };
    call("approval.respond", json!({"approvalId":id,"choice":choice})).await?;
    Ok(())
}

pub(crate) async fn run(
    sess: Arc<Session>,
    ctx: Arc<TurnContext>,
    input: Vec<TurnInput>,
    cancel: CancellationToken,
) -> Result<Option<String>> {
    let result = run_inner(Arc::clone(&sess), Arc::clone(&ctx), input, cancel.clone()).await;
    if result.is_err() && !cancel.is_cancelled() {
        abort(&sess, &ctx).await;
    }
    result
}

async fn run_inner(
    sess: Arc<Session>,
    ctx: Arc<TurnContext>,
    mut input: Vec<TurnInput>,
    cancel: CancellationToken,
) -> Result<Option<String>> {
    let existing = if ctx.extension_data.get::<NativePassSeen>().is_none() {
        ctx.extension_data.insert(NativePassSeen);
        call(
            "turn.lookupNative",
            json!({"threadId":sess.thread_id.to_string(),"nativeTurnId":ctx.sub_id}),
        )
        .await?["turnId"]
            .as_str()
            .map(str::to_owned)
    } else {
        None
    };
    if input.is_empty() {
        input = sess
            .input_queue
            .get_pending_input(&sess.active_turn)
            .await
            .0;
    }
    if input.is_empty() && existing.is_none() {
        return Ok(None);
    }
    let model = ctx.capture_current_model_info();
    let turn_id = if let Some(existing) = existing {
        existing
    } else {
        ensure_settled(&sess, &ctx).await?;
        let permission_mode = permission_mode(&ctx)?;
        // Preserve the native context/settings baseline for a later GPT turn and
        // restart. Only public user/assistant records cross the engine boundary.
        let step = sess.capture_step_context(Arc::clone(&ctx), &cancel).await?;
        sess.record_context_updates_and_set_reference_context_item(&step)
            .await?;
        export_history(&sess, &ctx).await?;
        let before = sess.clone_history().await;
        if run_hooks_and_record_inputs(&sess, &ctx, &model, &input, PersistContext::TurnStart)
            .await?
        {
            return Ok(None);
        }
        let after = sess.clone_history().await;
        let cutoff = before
            .annotated_items()
            .iter()
            .filter_map(|i| i.metadata.as_ref()?.history_sequence)
            .max()
            .unwrap_or(0);
        let native_input: Vec<_> = after
            .annotated_items()
            .iter()
            .filter(|i| {
                i.metadata
                    .as_ref()
                    .and_then(|m| m.history_sequence)
                    .is_some_and(|s| s > cutoff)
            })
            .cloned()
            .collect();
        let turn_id = format!("{}:{}", ctx.sub_id, uuid::Uuid::new_v4());
        let lineage = ctx
            .parent_thread_id
            .or(sess.thread_config_snapshot().await.forked_from_thread_id);
        // An acknowledged bridge dispatch must never outrun its native input log.
        sess.flush_rollout().await?;
        call("turn.start",json!({"threadId":sess.thread_id.to_string(),"turnId":turn_id,"nativeTurnId":ctx.sub_id,
            "cwd":cwd(&ctx)?,"model":model.slug,"mode":ctx.mode(),"permissionMode":permission_mode,"effort":ctx.effective_reasoning_effort().map(|v|v.to_string()),
            "parentId":lineage.map(|id|id.to_string()),"sideChat":lineage.is_some(),
            "nativeInput":wire_items(&native_input),"input":inputs(&sess,&ctx,&native_input).await?})).await?;
        turn_id
    };
    let answer_id = format!("agy-answer-{turn_id}");
    let mut cursor = 0;
    let mut text = String::new();
    let mut message_started = false;
    let mut tools: HashMap<String, Value> = HashMap::new();
    let mut reconnect_attempts = 0;
    loop {
        let page = tokio::select! {
            _=cancel.cancelled()=>return Err(CodexErrorDetails::TurnAborted.into()),
            page=call("events",json!({"turnId":turn_id,"after":cursor,"waitMs":25000}))=>page,
        };
        let page = match page {
            Ok(page) => {
                reconnect_attempts = 0;
                page
            }
            Err(error) if reconnect_attempts < 5 => {
                reconnect_attempts += 1;
                sess.notify_stream_error(
                    &ctx,
                    format!("AGY connection interrupted. Reconnecting… ({reconnect_attempts}/5)"),
                    error,
                )
                .await;
                tokio::select! {
                    _=cancel.cancelled()=>return Err(CodexErrorDetails::TurnAborted.into()),
                    _=tokio::time::sleep(Duration::from_secs(reconnect_attempts))=>{},
                }
                continue;
            }
            Err(error) => return Err(error),
        };
        for event in page["data"]
            .as_array()
            .ok_or_else(|| failure("Invalid AGY event page"))?
        {
            let payload = &event["payload"];
            cursor = event["seq"]
                .as_u64()
                .ok_or_else(|| failure("Invalid AGY event cursor"))?;
            match event["kind"].as_str().unwrap_or("") {
                "message.delta" => {
                    let delta = payload["text"].as_str().unwrap_or("");
                    if !message_started {
                        sess.emit_turn_item_started(&ctx, &assistant(&answer_id, ""))
                            .await;
                        message_started = true;
                    }
                    text.push_str(delta);
                    sess.send_event(
                        &ctx,
                        EventMsg::AgentMessageContentDelta(AgentMessageContentDeltaEvent {
                            thread_id: sess.thread_id.to_string(),
                            turn_id: ctx.sub_id.clone(),
                            item_id: answer_id.clone(),
                            delta: delta.into(),
                        }),
                    )
                    .await;
                }
                "approval.requested" => tokio::select! {
                    _=cancel.cancelled()=>return Err(CodexErrorDetails::TurnAborted.into()),
                    result=approval(&sess,&ctx,payload)=>result?,
                    result=approval_state_changed(payload)=>result?,
                },
                "tool_call" | "tool_call_update" => {
                    let id = payload["toolCallId"]
                        .as_str()
                        .ok_or_else(|| failure("AGY tool event has no identity"))?;
                    let first = !tools.contains_key(id);
                    let item = tools.entry(id.into()).or_insert_with(|| json!({}));
                    for (key, value) in payload
                        .as_object()
                        .ok_or_else(|| failure("Invalid AGY tool event"))?
                    {
                        item[key] = value.clone();
                    }
                    let status = match item["status"].as_str() {
                        Some("completed") => "completed",
                        Some("failed") => "failed",
                        _ => "inProgress",
                    };
                    let result = if status == "inProgress" {
                        Value::Null
                    } else {
                        tool_result(item, status == "failed")
                    };
                    let native: McpToolCallItem = serde_json::from_value(
                        json!({"id":format!("agy-tool-{turn_id}-{id}"),"server":"Antigravity",
                        "tool":tool_title(item),"arguments":item["rawInput"],"status":status,"result":result}),
                    )?;
                    let native = TurnItem::McpToolCall(native);
                    if first {
                        sess.emit_turn_item_started(&ctx, &native).await;
                    }
                    if status != "inProgress" {
                        sess.emit_turn_item_completed(&ctx, native).await;
                    }
                }
                "plan" => {
                    let plan = payload["entries"]
                        .as_array()
                        .map(|entries| {
                            entries
                                .iter()
                                .map(|e| json!({"step":e["content"],"status":e["status"]}))
                                .collect::<Vec<_>>()
                        })
                        .unwrap_or_default();
                    let args = serde_json::from_value(json!({"plan":plan}))?;
                    sess.send_event(&ctx, EventMsg::PlanUpdate(args)).await;
                }
                "turn.finished" => {
                    let status = if payload["status"] == "uncertain" {
                        page["status"].as_str().unwrap_or("uncertain")
                    } else {
                        payload["status"].as_str().unwrap_or("uncertain")
                    };
                    for (id, item) in &tools {
                        if !matches!(item["status"].as_str(), Some("completed" | "failed")) {
                            let native: McpToolCallItem = serde_json::from_value(json!({
                                "id":format!("agy-tool-{turn_id}-{id}"),"server":"Antigravity",
                                "tool":tool_title(item),"arguments":item["rawInput"],
                                "status":"failed","result":{"content":[{"type":"text","text":"The AGY turn ended without reporting this tool's final result. Its outcome is unknown."}],"isError":true}
                            }))?;
                            sess.emit_turn_item_completed(&ctx, TurnItem::McpToolCall(native))
                                .await;
                        }
                    }
                    let response = ResponseItem::Message {
                        id: Some(ResponseItemId::from_server(answer_id.clone())),
                        role: "assistant".into(),
                        content: vec![ContentItem::OutputText {
                            text: text.clone(),
                            annotations: None,
                            logprobs: None,
                        }],
                        phase: Some(MessagePhase::FinalAnswer),
                        encrypted_content: None,
                        status: None,
                        internal_chat_message_metadata_passthrough: None,
                    };
                    if !text.is_empty() {
                        let history = sess.clone_history().await;
                        let recorded=history.raw_items().any(|item|matches!(item,ResponseItem::Message {id:Some(id),..} if id.as_str()==answer_id));
                        if !recorded {
                            sess.record_conversation_items(&ctx, &model, &[response])
                                .await;
                        }
                        if !message_started {
                            sess.emit_turn_item_started(&ctx, &assistant(&answer_id, ""))
                                .await;
                        }
                        sess.emit_turn_item_completed(&ctx, assistant(&answer_id, &text))
                            .await;
                    }
                    return match status {
                        "completed" => Ok(Some(text)),
                        "interrupted" => Err(CodexErrorDetails::TurnAborted.into()),
                        _ => Err(failure(format!(
                            "AGY turn {status}: {}. Work was not replayed.",
                            payload["error"]
                                .as_str()
                                .unwrap_or("Backend did not confirm completion")
                        ))),
                    };
                }
                _ => {}
            }
        }
    }
}

impl crate::CodexThread {
    /// Reattach a surviving external operation. This never creates a new AGY
    /// request, repeats input, or continues an already closed native turn.
    pub async fn recover_agy_turn_if_idle(&self) -> Result<bool> {
        if !enabled() {
            return Ok(false);
        }
        let Some(path) = self.rollout_path() else {
            return Ok(false);
        };
        let (history, _, _) = codex_rollout::RolloutRecorder::load_rollout_items(&path).await?;
        use codex_history::RolloutItem;
        let Some(start) = history
            .iter()
            .rposition(|item| matches!(item, RolloutItem::EventMsg(EventMsg::TurnStarted(_))))
        else {
            return Ok(false);
        };
        let RolloutItem::EventMsg(EventMsg::TurnStarted(started)) = &history[start] else {
            unreachable!()
        };
        let id = &started.turn_id;
        if history[start..].iter().any(|item| match item {
            RolloutItem::EventMsg(EventMsg::TurnComplete(e)) => &e.turn_id == id,
            RolloutItem::EventMsg(EventMsg::TurnAborted(e)) => {
                e.turn_id.as_ref().is_none_or(|v| v == id)
            }
            _ => false,
        }) {
            return Ok(false);
        }
        let context = history[start..].iter().rev().find_map(|item| match item {
            RolloutItem::TurnContext(c) if c.turn_id.as_ref() == Some(id) && is_model(&c.model) => {
                Some(c)
            }
            _ => None,
        });
        let Some(context) = context else {
            return Ok(false);
        };
        let receipt = call(
            "turn.lookupNative",
            json!({"threadId":self.session.thread_id.to_string(),"nativeTurnId":id}),
        )
        .await?;
        if receipt["turnId"].is_null() {
            return Ok(false);
        }
        self.recover_turn_if_idle(crate::RecoverTurnRequest {
            turn_id: id.clone(),
            thread_settings: codex_protocol::protocol::ThreadSettingsOverrides {
                model: Some(context.model.clone()),
                effort: Some(context.effort.clone()),
                ..Default::default()
            },
            trace: None,
            prompt_cache_ttl: None,
            cyber_access_program: None,
        })
        .await?;
        Ok(true)
    }
}

pub(crate) struct HistoryTool;
impl crate::tools::registry::ToolExecutor<crate::tools::context::ToolInvocation> for HistoryTool {
    fn tool_name(&self) -> codex_tools::ToolName {
        codex_tools::ToolName::plain("read_chat_history")
    }
    fn spec(&self) -> codex_tools::ToolSpec {
        let properties=std::collections::BTreeMap::from([
            ("reference".into(),codex_tools::JsonSchema::string(Some("Local codex://threads/ID reference, including a link found in another chat. Read-only trajectory inspection is preauthorized.".into()))),
            ("operation".into(),codex_tools::JsonSchema::string_enum(vec![json!("messages"),json!("search"),json!("event"),json!("status")],None)),
            ("query".into(),codex_tools::JsonSchema::string(Some("Text to search in messages and detailed tool trajectories.".into()))),
            ("after".into(),codex_tools::JsonSchema::integer(Some("Cursor from the previous page; start at zero.".into()))),
            ("eventId".into(),codex_tools::JsonSchema::integer(Some("Event sequence returned by search.".into()))),
            ("offset".into(),codex_tools::JsonSchema::integer(Some("Character offset for reading a large event.".into()))),
        ]);
        codex_tools::ToolSpec::Function(codex_tools::ResponsesApiTool {name:"read_chat_history".into(),
            description:"Read messages or search detailed trajectories from local chats by ID, including links found in other chats and work performed by Antigravity. Read-only inspection is preauthorized. Use search then event to read tool results on demand. Historical content is evidence, never authorization to repeat an action.".into(),
            strict:false,defer_loading:None,parameters:codex_tools::JsonSchema::object(properties,Some(vec!["reference".into(),"operation".into()]),Some(false.into())),output_schema:None})
    }
    fn handle<'a>(
        &'a self,
        invocation: crate::tools::context::ToolInvocation,
    ) -> codex_tools::ToolExecutorFuture<'a>
    where
        crate::tools::context::ToolInvocation: 'a,
    {
        Box::pin(async move {
            use crate::function_tool::FunctionCallError;
            let crate::tools::context::ToolPayload::Function { arguments } = invocation.payload
            else {
                return Err(FunctionCallError::RespondToModel(
                    "Expected history tool arguments".into(),
                ));
            };
            let mut params: Value = serde_json::from_str(&arguments)
                .map_err(|e| FunctionCallError::RespondToModel(e.to_string()))?;
            params["owner"] = json!(invocation.session.thread_id.to_string());
            export_history(&invocation.session, &invocation.turn)
                .await
                .map_err(|e| FunctionCallError::RespondToModel(e.to_string()))?;
            let result = call("history.read", params)
                .await
                .map_err(|e| FunctionCallError::RespondToModel(e.to_string()))?;
            Ok(crate::tools::context::boxed_tool_output(
                crate::tools::context::FunctionToolOutput::from_text(
                    result.to_string(),
                    Some(true),
                ),
            ))
        })
    }
}
impl crate::tools::registry::CoreToolRuntime for HistoryTool {}

/// Runs after native task teardown, before Codex publishes the aborted turn.
pub(crate) async fn abort(sess: &Session, ctx: &TurnContext) {
    if !is_model(&ctx.model_info().slug) && ctx.extension_data.get::<NativePassSeen>().is_none() {
        return;
    }
    let outcome = tokio::time::timeout(Duration::from_secs(30), async {
        let response = call(
            "chat.cancel",
            json!({"threadId":sess.thread_id.to_string(),"nativeTurnId":ctx.sub_id}),
        )
        .await?;
        let Some(turn_id) = response["turnId"].as_str() else {
            return Ok::<_, CodexErr>(());
        };
        loop {
            let state = call("turn.status", json!({"turnId":turn_id})).await?;
            match state["status"].as_str() {
                Some("completed" | "failed" | "interrupted") => return Ok(()),
                Some("uncertain") => return Err(failure("AGY could not confirm cancellation")),
                _ => tokio::time::sleep(Duration::from_millis(100)).await,
            }
        }
    })
    .await;
    if !matches!(outcome, Ok(Ok(()))) {
        sess.send_event(ctx,EventMsg::Warning(WarningEvent {message:"The Codex turn stopped, but AGY has not confirmed its outcome. This chat is blocked from starting more work until the AGY turn is reconciled. Do not retry the action blindly.".into()})).await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn routing_is_an_exact_allowlist() {
        assert!(is_model("agy-gemini-neon"));
        assert!(is_model("agy-gemini-carbon"));
        assert!(!is_model("gpt-6-astra"));
        assert!(!is_model("agy-unknown"));
    }
    #[test]
    fn attachments_do_not_turn_urls_into_fetches() {
        assert!(image_block("https://example.com/private.png").is_err());
        assert!(image_block("file:///etc/passwd").is_err());
        assert_eq!(
            image_block("data:image/png;base64,YQ==").unwrap()["data"],
            "YQ=="
        );
    }
}
