@echo off
title 职途罗盘 后端服务
cd /d "%~dp0backend"

rem ---- 1. 端口占用检测 ----
netstat -ano | findstr /c:":8000 " | findstr /c:"LISTENING" >nul
if %errorlevel%==0 (
  echo [!] 8000 端口已被占用，服务可能已经在跑。
  echo     显示的最后一列是监听进程 PID，重启前先在 PowerShell 执行：
  echo         Stop-Process -Id 那个PID
  netstat -ano | findstr /c:":8000 " | findstr /c:"LISTENING"
  pause
  exit /b 1
)

rem ---- 2. 取密钥：环境变量没有就读 backend\.env ----
if not defined DEEPSEEK_API_KEY (
  if exist .env (
    for /f "tokens=1,* delims==" %%a in (.env) do (
      if /i "%%a"=="DEEPSEEK_API_KEY" set "DEEPSEEK_API_KEY=%%b"
    )
  )
)
if not defined DEEPSEEK_API_KEY (
  echo [x] 缺少 DEEPSEEK_API_KEY：在 backend 目录新建 .env 文件，
  echo     写一行：DEEPSEEK_API_KEY=你的key
  pause
  exit /b 1
)

rem ---- 3. 激活 venv，裸敲启动 ----
call .venv\Scripts\activate.bat
echo [ok] 启动中：http://127.0.0.1:8000   （Ctrl+C 停止）
uvicorn main:app --host 127.0.0.1 --port 8000
