"""命令行启动脚本；复用 bot.py，避免两套初始化逻辑。"""

if __name__ == "__main__":
    import bot

    bot.nonebot.run()
