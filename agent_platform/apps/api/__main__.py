import uvicorn

from agent_platform.apps.settings import Settings
from .main import create_app


def main():
    settings = Settings.from_env()
    uvicorn.run(create_app(settings=settings), host="127.0.0.1", port=8780, proxy_headers=False)


if __name__ == "__main__":
    main()
