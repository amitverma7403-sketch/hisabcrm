import uvicorn

from app import config

if __name__ == "__main__":
    uvicorn.run("app.main:app", host=config.env("HOST", "127.0.0.1"), port=int(config.env("PORT", "8800")))
