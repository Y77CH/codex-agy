//! Keep desktop REPL registration compatible with Local Work for this host.
//!
//! The desktop may copy its CLI override into a literal REPL environment entry
//! on every startup. Local Work requires runtime-path inheritance instead. Only
//! remove our exact launcher's literal, and only when that inheritance already
//! exists. All edits still pass the normal config requirements and writer.

use toml::Value;

pub(super) fn managed_repl_routes(config: &Value, launcher: &str) -> Vec<String> {
    if launcher.is_empty() {
        return Vec::new();
    }
    ["node_repl", "cua_repl"]
        .into_iter()
        .filter(|name| {
            let Some(server) = config
                .get("mcp_servers")
                .and_then(|servers| servers.get(name))
            else {
                return false;
            };
            server
                .get("env_vars")
                .and_then(Value::as_array)
                .is_some_and(|vars| {
                    vars.iter()
                        .any(|value| value.as_str() == Some("CODEX_APP_RUNTIME_CLI_PATH"))
                })
                && server
                    .get("env")
                    .and_then(|env| env.get("CODEX_CLI_PATH"))
                    .and_then(Value::as_str)
                    == Some(launcher)
        })
        .map(|name| format!("mcp_servers.{name}.env.CODEX_CLI_PATH"))
        .collect()
}

#[cfg(test)]
mod tests {
    use super::managed_repl_routes;

    #[test]
    fn selects_only_owned_literals_with_runtime_inheritance() {
        let config = toml::toml! {
            [mcp_servers.node_repl]
            env_vars = ["PATH", "CODEX_APP_RUNTIME_CLI_PATH"]
            [mcp_servers.node_repl.env]
            CODEX_CLI_PATH = "/fixture/codex-agy"
            KEEP = "untouched"
            [mcp_servers.cua_repl]
            env_vars = ["CODEX_APP_RUNTIME_CLI_PATH"]
            [mcp_servers.cua_repl.env]
            CODEX_CLI_PATH = "/someone-elses/cli"
        };
        assert_eq!(
            managed_repl_routes(&config.into(), "/fixture/codex-agy"),
            vec!["mcp_servers.node_repl.env.CODEX_CLI_PATH"]
        );
    }

    #[test]
    fn missing_inheritance_or_launcher_does_not_change_routing() {
        let config: toml::Value = toml::toml! {
            [mcp_servers.node_repl.env]
            CODEX_CLI_PATH = "/fixture/codex-agy"
        }
        .into();
        assert!(managed_repl_routes(&config, "/fixture/codex-agy").is_empty());
        assert!(managed_repl_routes(&config, "").is_empty());
    }
}
