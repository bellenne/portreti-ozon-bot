"""Запуск: python run.py  (адрес/порт: HOST, PORT в .env)"""
import os

import uvicorn

if __name__ == "__main__":
    from dotenv import load_dotenv

    load_dotenv()
    ssl = {}
    if os.getenv("SSL_CERTFILE") and os.getenv("SSL_KEYFILE"):
        # HTTPS нужен воркеру изображений: он подключается только по https://
        ssl = {"ssl_certfile": os.environ["SSL_CERTFILE"], "ssl_keyfile": os.environ["SSL_KEYFILE"]}
    uvicorn.run("app.main:app", host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "8000")),
                proxy_headers=True, forwarded_allow_ips=os.getenv("FORWARDED_ALLOW_IPS", "127.0.0.1"), **ssl)
