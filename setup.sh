#!/bin/bash
set -e

echo "======================================"
echo "  影片轉重點摘要工具 — 安裝程式"
echo "======================================"
echo ""

# 檢查 macOS
if [[ "$OSTYPE" != "darwin"* ]]; then
  echo "❌ 此工具僅支援 macOS"
  exit 1
fi

# 安裝 Homebrew
if ! command -v brew &>/dev/null; then
  echo "📦 安裝 Homebrew..."
  /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
else
  echo "✅ Homebrew 已安裝"
fi

# 安裝 ffmpeg
if ! command -v ffmpeg &>/dev/null; then
  echo "📦 安裝 ffmpeg..."
  brew install ffmpeg
else
  echo "✅ ffmpeg 已安裝"
fi

# 安裝 whisper-cpp
if ! command -v whisper-cli &>/dev/null; then
  echo "📦 安裝 whisper-cpp..."
  brew install whisper-cpp
else
  echo "✅ whisper-cpp 已安裝"
fi

# 安裝 Node.js
if ! command -v node &>/dev/null; then
  echo "📦 安裝 Node.js..."
  brew install node
else
  echo "✅ Node.js 已安裝"
fi

# 安裝 Gemini CLI
if ! command -v gemini &>/dev/null; then
  echo "📦 安裝 Gemini CLI..."
  npm install -g @google/gemini-cli
else
  echo "✅ Gemini CLI 已安裝（$(gemini --version)）"
fi

# 下載 Whisper 模型
MODEL_DIR="$(dirname "$0")/models"
MODEL_PATH="$MODEL_DIR/ggml-large-v3-turbo.bin"
mkdir -p "$MODEL_DIR"
if [ ! -f "$MODEL_PATH" ]; then
  echo "📥 下載 Whisper 模型（約 1.5GB，請稍候...）"
  curl -L "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo.bin" \
    -o "$MODEL_PATH" --progress-bar
  echo "✅ 模型下載完成"
else
  echo "✅ Whisper 模型已存在"
fi

# 安裝 Python 套件
echo "📦 安裝 Python 套件..."
pip3 install -q flask python-dotenv google-generativeai google-auth google-auth-oauthlib \
  google-api-python-client yt-dlp python-docx opencc-python-reimplemented \
  reportlab fpdf2 weasyprint 2>/dev/null || \
pip3 install --break-system-packages -q flask python-dotenv google-generativeai google-auth \
  google-auth-oauthlib google-api-python-client yt-dlp python-docx \
  opencc-python-reimplemented reportlab fpdf2 2>/dev/null || true

# 建立 .env
ENV_FILE="$(dirname "$0")/.env"
if [ ! -f "$ENV_FILE" ]; then
  cp "$(dirname "$0")/.env.example" "$ENV_FILE"
  echo "✅ 建立 .env 設定檔"
fi

echo ""
echo "======================================"
echo "  安裝完成！"
echo "======================================"
echo ""
echo "接下來請執行："
echo ""
echo "  1. 授權 Gemini CLI（只需一次）："
echo "     gemini"
echo "     → 選 'Login with Google'，完成授權後按 Ctrl+C 離開"
echo ""
echo "  2. 啟動工具："
echo "     雙擊 start.command"
echo "     或執行：bash start.command"
echo ""
echo "  3. 開啟瀏覽器前往 http://127.0.0.1:5001"
echo ""
