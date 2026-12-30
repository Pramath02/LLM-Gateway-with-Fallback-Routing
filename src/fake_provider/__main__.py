import os

import uvicorn

from fake_provider.app import create_app

if __name__ == "__main__":
    uvicorn.run(
        create_app(),
        host=os.environ.get("FAKE_PROVIDER_HOST", "127.0.0.1"),
        port=9100,
        access_log=False,
    )
