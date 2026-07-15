module.exports = {
  apps: [
    {
      name: "ollama-telegram-bot",
      cwd: "E:\\Personal\\ollama-telegram-bot",
      script: "uvicorn",
      args: "main:app --host 0.0.0.0 --port 7777",
      interpreter: "none",
      autorestart: true
    },
    {
      name: "cf-telegram-bot",
      cwd: "E:\\Personal\\ollama-telegram-bot",
      script: "C:\\Program Files (x86)\\cloudflared\\cloudflared.exe",
      args: "tunnel --metrics 127.0.0.1:20245 --loglevel info --url http://127.0.0.1:7777",
      interpreter: "none",
      out_file: "./logs/cf-telegram-bot.log",
      error_file: "./logs/cf-telegram-bot-error.log"
    },
    {
      name: "telegram-webhook-updater",
      cwd: "E:\\Personal\\ollama-telegram-bot",
      script: "telegram_webhook.py",
      interpreter: "python",
      autorestart: true
    }
  ]
};