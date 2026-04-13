#!/bin/bash

# 切換到腳本所在目錄
cd "$(dirname "$0")"

# 檢查是否已安裝
if ! command -v whisper-cli &>/dev/null; then
  echo "❌ 尚未完成安裝，請先執行 setup.sh"
  echo "   bash setup.sh"
  read -p "按 Enter 關閉..."
  exit 1
fi

if ! command -v gemini &>/dev/null; then
  echo "❌ 找不到 Gemini CLI，請先執行 setup.sh"
  read -p "按 Enter 關閉..."
  exit 1
fi

# 檢查 port 是否已在使用
if lsof -i :5001 &>/dev/null; then
  echo "⚠️  Port 5001 已被佔用，嘗試停止舊程序..."
  lsof -i :5001 | awk '/LISTEN/{print $2}' | xargs kill -9 2>/dev/null
  sleep 1
fi

echo "🚀 啟動影片轉重點摘要工具..."
echo "   瀏覽器請前往 http://127.0.0.1:5001"
echo "   按 Ctrl+C 停止服務"
echo ""

# 啟動 Flask app
python3 app.py
