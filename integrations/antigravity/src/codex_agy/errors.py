class BridgeError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code

    def wire(self):
        return {"code": self.code, "message": str(self)}
