import os

import uvicorn


class EdgeServer(uvicorn.Server):
    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        if self.started:
            url = f"http://localhost:{self.config.port}"
            try:
                os.startfile("microsoft-edge:" + url)
            except OSError as exc:
                print(f"Could not open Microsoft Edge ({exc}). Open {url} in Edge.")


if __name__ == "__main__":
    config = uvicorn.Config("app.main:app", host="127.0.0.1", port=8000)
    try:
        EdgeServer(config).run()
    except KeyboardInterrupt:
        print("\nServer stopped.")
