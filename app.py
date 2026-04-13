import os
import ssl
import glob
import json
import time
import uuid
import threading
import tempfile
import subprocess
from google import genai
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from flask import Flask, request, jsonify, render_template, send_file
from werkzeug.utils import secure_filename
from reportlab.pdfgen import canvas
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from docx import Document
from docx.shared import Pt, RGBColor, Inches
from docx.enum.text import WD_ALIGN_PARAGRAPH

from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), '.env'))

ssl._create_default_https_context = ssl._create_unverified_context

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 500 * 1024 * 1024
UPLOAD_FOLDER = os.path.join(os.path.dirname(__file__), 'uploads')
MODELS_DIR = os.path.join(os.path.dirname(__file__), 'models')
BASE_DIR = os.path.dirname(__file__)
CREDENTIALS_FILE = os.path.join(BASE_DIR, 'credentials.json')
TOKEN_FILE = os.path.join(BASE_DIR, 'token.json')
GDRIVE_SCOPES = ['https://www.googleapis.com/auth/drive.file']
GDRIVE_FOLDER_NAME = '影片轉重點摘要'
WHISPER_CLI = '/opt/homebrew/bin/whisper-cli'
ALLOWED_EXTENSIONS = {'mp3', 'mp4', 'wav', 'm4a', 'mov', 'avi', 'webm', 'ogg', 'flac'}
GEMINI_API_KEY = os.environ.get('GEMINI_API_KEY', '')
GEMINI_CLI = os.environ.get('GEMINI_CLI_PATH', 'gemini')
WHISPER_MODEL_DEFAULT = 'large-v3-turbo'
CHUNK_SIZE_WORDS = 2000
CLI_DIRECT_LIMIT = 6000   # 超過此字元數直接改分段，避免 CLI streaming 中斷
HISTORY_FILE = os.path.join(BASE_DIR, 'history.json')
PROMPTS_FILE = os.path.join(BASE_DIR, 'prompts.json')

# 任務進度儲存
tasks = {}

# 批次排隊
import queue as queue_module
task_queue = queue_module.Queue()
queue_worker_started = False


def queue_worker():
    """背景執行緒，依序處理排隊中的任務"""
    while True:
        item = task_queue.get()
        try:
            process_task(**item)
        finally:
            task_queue.task_done()


def ensure_worker():
    global queue_worker_started
    if not queue_worker_started:
        t = threading.Thread(target=queue_worker, daemon=True)
        t.start()
        queue_worker_started = True


def load_prompts():
    if not os.path.exists(PROMPTS_FILE):
        return []
    try:
        with open(PROMPTS_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return []


def load_history():
    if not os.path.exists(HISTORY_FILE):
        return []
    try:
        with open(HISTORY_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return []


def save_to_history(result):
    history = load_history()
    entry = {**result, 'id': str(uuid.uuid4()), 'saved_at': time.strftime('%Y-%m-%dT%H:%M:%S')}
    history.insert(0, entry)
    history = history[:100]
    with open(HISTORY_FILE, 'w', encoding='utf-8') as f:
        json.dump(history, f, ensure_ascii=False, indent=2)


def set_progress(task_id, step, message):
    if task_id in tasks:
        tasks[task_id]['step'] = step
        tasks[task_id]['message'] = message
        tasks[task_id]['log'].append(message)
        print(f'[{task_id[:6]}] {message}')


def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def download_youtube_audio(url, output_dir, task_id):
    set_progress(task_id, 'download', '正在下載 YouTube 音訊...')
    output_path = os.path.join(output_dir, '%(id)s.%(ext)s')
    ydl_opts = {
        'format': 'bestaudio/best',
        'outtmpl': output_path,
        'quiet': True,
        'no_warnings': True,
        'nocheckcertificate': True,
    }
    import yt_dlp
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        video_id = info['id']
        title = info.get('title', video_id)
        upload_date_raw = info.get('upload_date', '')
        upload_date = ''
        if upload_date_raw and len(upload_date_raw) == 8:
            upload_date = f"{upload_date_raw[:4]}-{upload_date_raw[4:6]}-{upload_date_raw[6:]}"

    matches = glob.glob(os.path.join(output_dir, f'{video_id}.*'))
    if not matches:
        raise Exception(f'下載完成但找不到音訊檔案')
    set_progress(task_id, 'download', f'下載完成：{title}')
    return matches[0], title, upload_date


def transcribe_audio(filepath, model_name, language, task_id):
    model_path = os.path.join(MODELS_DIR, f'ggml-{model_name}.bin')
    if not os.path.exists(model_path):
        raise Exception(f'找不到模型檔案：{model_path}')

    set_progress(task_id, 'convert', '正在將音訊轉換為 WAV 格式...')
    wav_path = filepath + '_converted.wav'
    try:
        conv = subprocess.run([
            'ffmpeg', '-y', '-i', filepath,
            '-ar', '16000', '-ac', '1', '-c:a', 'pcm_s16le', wav_path,
        ], capture_output=True, text=True)
        if conv.returncode != 0:
            raise Exception(f'ffmpeg 轉檔失敗：{conv.stderr[:300]}')

        set_progress(task_id, 'transcribe', f'正在用 whisper-cli ({model_name}) 轉錄語音...')

        # 語言對應表
        lang_map = {'zh': 'zh', 'en': 'en', 'ja': 'ja', 'ko': 'ko'}
        cmd = [
            WHISPER_CLI,
            '--model', model_path,
            '--no-prints',
            '--file', wav_path,
        ]
        if language and language != 'auto':
            cmd += ['--language', lang_map.get(language, language)]

        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise Exception(f'whisper-cli 錯誤：{result.stderr[:500]}')

        import re
        import opencc
        lines = result.stdout.splitlines()

        # 帶時間戳版本（只取起始時間）
        timestamped_lines = []
        for l in lines:
            m = re.match(r'\[(\d{2}:\d{2}:\d{2})\.\d{3} --> \d{2}:\d{2}:\d{2}\.\d{3}\]\s*(.*)', l)
            if m:
                t, text = m.groups()
                if text.strip():
                    timestamped_lines.append(f'[{t}] {text.strip()}')
        transcript_timestamped = '\n'.join(timestamped_lines)

        # 純文字版本
        clean_lines = [re.sub(r'\[\d{2}:\d{2}:\d{2}\.\d{3} --> \d{2}:\d{2}:\d{2}\.\d{3}\]\s*', '', l).strip()
                       for l in lines]
        transcript = ' '.join(l for l in clean_lines if l).strip()

        if not transcript:
            raise Exception('轉錄結果為空，請確認音訊內容或嘗試指定語言')

        # 中文輸出轉成繁體中文
        if not language or language in ('zh', 'auto'):
            converter = opencc.OpenCC('s2tw')
            transcript = converter.convert(transcript)
            transcript_timestamped = converter.convert(transcript_timestamped)

        set_progress(task_id, 'transcribe', f'轉錄完成，共 {len(transcript)} 字元')

        detected_lang = ''
        for line in result.stderr.splitlines():
            if 'auto-detected language:' in line:
                detected_lang = line.split(':')[-1].strip().split()[0]
                break

        return transcript, transcript_timestamped, detected_lang
    finally:
        if os.path.exists(wav_path):
            os.remove(wav_path)


def _clean_gemini_output(text):
    text = text.strip()
    if text.startswith('```'):
        text = text.split('\n', 1)[1].rsplit('```', 1)[0].strip()
    return text


def _call_gemini_api(client, prompt):
    response = client.models.generate_content(
        model='gemini-2.0-flash', contents=prompt)
    return _clean_gemini_output(response.text)


def _call_gemini_cli(prompt):
    # 用空白臨時目錄執行，避免 Gemini CLI 掃描任何 workspace 造成 payload 過大
    with tempfile.TemporaryDirectory() as tmpdir:
        result = subprocess.run(
            [GEMINI_CLI],
            input=prompt,
            capture_output=True, text=True, timeout=360,
            cwd=tmpdir
        )
    if result.returncode != 0:
        raise Exception(f'Gemini CLI 錯誤：{result.stderr[:500]}')
    return _clean_gemini_output(result.stdout)


def _split_transcript(transcript, chunk_size=CHUNK_SIZE_WORDS):
    words = transcript.split()
    return [' '.join(words[i:i+chunk_size]) for i in range(0, len(words), chunk_size)]


def summarize_with_gemini(transcript, title, api_key, task_id, custom_prompt='', output_lang='繁體中文'):
    use_cli = not api_key

    def call(prompt):
        if use_cli:
            return _call_gemini_cli(prompt)
        client = genai.Client(api_key=api_key)
        return _call_gemini_api(client, prompt)

    custom_instruction = f'\n\n額外分析要求：{custom_prompt}' if custom_prompt else ''
    final_prompt = f"""你是專業內容分析師。以下是影片「{title}」的完整逐字稿。
請仔細閱讀全文，以{output_lang}產生完整分析報告。{custom_instruction}

逐字稿：
{transcript}

請嚴格回傳以下 JSON 格式，不要加任何 markdown 或額外文字：
{{
  "topic": "影片主題（一句話說明核心內容）",
  "summary": "影片重點摘要（3-6 段，完整涵蓋所有內容）",
  "key_info": ["重要資訊1", "重要資訊2", ...（至少 8 點）],
  "conclusion": ["具體行動建議1", "具體行動建議2", ...（至少 5 點）]
}}"""

    # CLI 模式下逐字稿過長直接分段，避免 streaming 中斷
    force_chunk = use_cli and len(transcript) > CLI_DIRECT_LIMIT

    set_progress(task_id, 'summarize', f'AI 分析中（{"Gemini CLI" if use_cli else "Gemini API"}）...')

    if not force_chunk:
        try:
            result_text = call(final_prompt)
            return json.loads(result_text)
        except Exception as e:
            should_chunk = (
                'too large' in str(e).lower() or
                'token' in str(e).lower() or
                'timed out' in str(e).lower() or
                'timeout' in str(e).lower() or
                'socket hang up' in str(e).lower() or
                'premature close' in str(e).lower() or
                isinstance(e, subprocess.TimeoutExpired) or
                isinstance(e, json.JSONDecodeError)
            )
            if not should_chunk:
                raise
            set_progress(task_id, 'summarize', f'連線中斷，改用分段分析...')
    else:
        set_progress(task_id, 'summarize', f'逐字稿較長，使用分段分析...')

    chunks = _split_transcript(transcript)
    total = len(chunks)
    chunk_summaries = []
    for idx, chunk in enumerate(chunks):
        set_progress(task_id, 'summarize', f'AI 分析第 {idx+1}/{total} 段...')
        p = f"""你是專業內容分析師。以下是影片「{title}」逐字稿的第 {idx+1}/{total} 段。
請萃取這段的重點，條列出主要論點、重要數據或事實、關鍵觀念。
只回傳重點條列，每點一行，用「・」開頭。

逐字稿：
{chunk}"""
        chunk_summaries.append(call(p))

    set_progress(task_id, 'summarize', '整合所有段落，產生最終報告...')
    combined = '\n'.join(chunk_summaries)
    merge_prompt = f"""你是專業內容分析師。以下是影片「{title}」各段落的重點整理。
請根據這些重點，以{output_lang}產生完整分析報告。{custom_instruction}

各段重點：
{combined}

請嚴格回傳以下 JSON 格式，不要加任何 markdown 或額外文字：
{{
  "topic": "影片主題（一句話說明核心內容）",
  "summary": "影片重點摘要（3-6 段，完整涵蓋所有段落內容）",
  "key_info": ["重要資訊1", "重要資訊2", ...（至少 8 點）],
  "conclusion": ["具體行動建議1", "具體行動建議2", ...（至少 5 點）]
}}"""
    result_text = call(merge_prompt)
    return json.loads(result_text)


def generate_docx(data):
    doc = Document()
    section = doc.sections[0]
    section.page_width = Inches(8.5)
    section.page_height = Inches(11)
    section.left_margin = Inches(1.2)
    section.right_margin = Inches(1.2)
    section.top_margin = Inches(1)
    section.bottom_margin = Inches(1)

    def add_heading(text, level=1, color=None):
        p = doc.add_heading(text, level=level)
        if color and p.runs:
            p.runs[0].font.color.rgb = RGBColor(*color)
        return p

    def add_body(text):
        p = doc.add_paragraph(text)
        if p.runs: p.runs[0].font.size = Pt(11)
        return p

    def add_divider():
        p = doc.add_paragraph('─' * 50)
        if p.runs:
            p.runs[0].font.color.rgb = RGBColor(200, 200, 200)
            p.runs[0].font.size = Pt(9)

    title_p = doc.add_heading(data['title'] or '影片摘要', 0)
    title_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    add_divider()

    add_heading('基本資訊', level=2, color=(70, 130, 180))
    info_rows = [
        ('影片名稱', data['title']),
        ('影片發布時間', data['upload_date'] or '—'),
        ('處理時間', data['processing_time']),
        ('偵測語言', data['detected_language'] or '—'),
    ]
    if data.get('youtube_url'):
        info_rows.append(('轉錄來源連結', data['youtube_url']))
    for label, value in info_rows:
        p = doc.add_paragraph()
        r = p.add_run(f'{label}：'); r.bold = True; r.font.size = Pt(11)
        r2 = p.add_run(value); r2.font.size = Pt(11)
    doc.add_paragraph()

    add_heading('影片主題', level=2, color=(70, 130, 180))
    add_body(data['analysis'].get('topic', '—'))
    doc.add_paragraph()

    add_heading('影片重點摘要', level=2, color=(70, 130, 180))
    add_body(data['analysis'].get('summary', '—'))
    doc.add_paragraph()

    add_heading('關鍵資訊', level=2, color=(70, 130, 180))
    for item in data['analysis'].get('key_info', []):
        p = doc.add_paragraph(item, style='List Bullet')
        if p.runs: p.runs[0].font.size = Pt(11)
    doc.add_paragraph()

    add_heading('結論與行動建議', level=2, color=(70, 130, 180))
    for item in data['analysis'].get('conclusion', []):
        p = doc.add_paragraph(item, style='List Bullet')
        if p.runs: p.runs[0].font.size = Pt(11)
    doc.add_paragraph()

    add_divider()
    add_heading('完整逐字稿', level=2, color=(100, 100, 100))
    p = doc.add_paragraph(data['transcript'])
    if p.runs:
        p.runs[0].font.size = Pt(10)
        p.runs[0].font.color.rgb = RGBColor(80, 80, 80)

    tmp = tempfile.NamedTemporaryFile(delete=False, suffix='.docx')
    doc.save(tmp.name)
    return tmp.name


def get_gdrive_service():
    """取得 Google Drive API 服務，第一次執行會開啟瀏覽器授權"""
    creds = None
    if os.path.exists(TOKEN_FILE):
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, GDRIVE_SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_FILE, GDRIVE_SCOPES)
            creds = flow.run_local_server(port=0)
        with open(TOKEN_FILE, 'w') as f:
            f.write(creds.to_json())
    return build('drive', 'v3', credentials=creds)


def get_or_create_gdrive_folder(service, folder_name):
    """找到或建立指定名稱的 Google Drive 資料夾，回傳 folder_id"""
    query = f"name='{folder_name}' and mimeType='application/vnd.google-apps.folder' and trashed=false"
    results = service.files().list(q=query, fields='files(id, name)').execute()
    files = results.get('files', [])
    if files:
        return files[0]['id']
    # 不存在就建立
    folder = service.files().create(body={
        'name': folder_name,
        'mimeType': 'application/vnd.google-apps.folder'
    }, fields='id').execute()
    return folder['id']


def upload_to_gdrive(docx_path, filename, task_id):
    """上傳 docx 到 Google Drive 的指定資料夾，回傳檔案連結"""
    set_progress(task_id, 'upload', '正在上傳到 Google Drive...')
    service = get_gdrive_service()
    folder_id = get_or_create_gdrive_folder(service, GDRIVE_FOLDER_NAME)
    media = MediaFileUpload(
        docx_path,
        mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document'
    )
    file_meta = {'name': filename, 'parents': [folder_id]}
    uploaded = service.files().create(
        body=file_meta, media_body=media, fields='id, webViewLink'
    ).execute()
    set_progress(task_id, 'upload', f'已上傳到 Google Drive')
    return uploaded.get('webViewLink', '')


def process_task(task_id, youtube_url, file_path, file_title,
                 model_name, language, gemini_key, custom_prompt='', output_lang='繁體中文'):
    start_time = time.time()
    filepath = None
    tasks[task_id]['status'] = 'running'
    try:
        os.makedirs(UPLOAD_FOLDER, exist_ok=True)

        if youtube_url:
            filepath, title, upload_date = download_youtube_audio(
                youtube_url, UPLOAD_FOLDER, task_id)
        else:
            filepath = file_path
            title = file_title
            upload_date = ''

        transcript, transcript_timestamped, detected_lang = transcribe_audio(
            filepath, model_name, language, task_id)

        elapsed = time.time() - start_time
        mins, secs = divmod(int(elapsed), 60)
        processing_time = f'{mins} 分 {secs} 秒' if mins else f'{secs} 秒'

        analysis = summarize_with_gemini(transcript, title, gemini_key, task_id, custom_prompt, output_lang)

        result = {
            'transcript': transcript,
            'transcript_timestamped': transcript_timestamped,
            'analysis': analysis,
            'title': title,
            'upload_date': upload_date,
            'processing_time': processing_time,
            'detected_language': detected_lang,
            'youtube_url': youtube_url or '',
            'gdrive_link': '',
        }

        # 自動上傳到 Google Drive（需要 credentials.json，沒有則跳過）
        if os.path.exists(CREDENTIALS_FILE):
            try:
                docx_path = generate_docx(result)
                safe_title = ''.join(c for c in title if c.isalnum() or c in ' _-（）')
                filename = f"{safe_title[:40]}_摘要.docx"
                gdrive_link = upload_to_gdrive(docx_path, filename, task_id)
                result['gdrive_link'] = gdrive_link
                if os.path.exists(docx_path):
                    os.remove(docx_path)
            except Exception as e:
                set_progress(task_id, 'upload', f'Google Drive 上傳失敗：{e}')
        else:
            set_progress(task_id, 'upload', '未設定 Google Drive，略過上傳')

        save_to_history(result)
        set_progress(task_id, 'done', '處理完成！')
        tasks[task_id]['result'] = result
        tasks[task_id]['status'] = 'done'

    except Exception as e:
        tasks[task_id]['status'] = 'error'
        tasks[task_id]['error'] = str(e)
        set_progress(task_id, 'error', f'錯誤：{e}')
    finally:
        if filepath and os.path.exists(filepath):
            os.remove(filepath)


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/prompts', methods=['GET'])
def get_prompts():
    return jsonify(load_prompts())


@app.route('/prompts', methods=['POST'])
def create_prompt():
    data = request.get_json() or {}
    name = data.get('name', '').strip()
    prompt = data.get('prompt', '').strip()
    if not name or not prompt:
        return jsonify({'error': '請填寫名稱和提示詞'}), 400
    prompts = load_prompts()
    entry = {'id': str(uuid.uuid4()), 'name': name, 'prompt': prompt,
             'created_at': time.strftime('%Y-%m-%dT%H:%M:%S')}
    prompts.insert(0, entry)
    with open(PROMPTS_FILE, 'w', encoding='utf-8') as f:
        json.dump(prompts, f, ensure_ascii=False, indent=2)
    return jsonify(entry)


@app.route('/prompts/<pid>', methods=['DELETE'])
def delete_prompt(pid):
    prompts = [p for p in load_prompts() if p.get('id') != pid]
    with open(PROMPTS_FILE, 'w', encoding='utf-8') as f:
        json.dump(prompts, f, ensure_ascii=False, indent=2)
    return jsonify({'ok': True})


@app.route('/download-srt', methods=['POST'])
def download_srt():
    import re as _re
    data = request.get_json() or {}
    ts = data.get('transcript_timestamped', '')
    title = data.get('title', '字幕')
    parsed = []
    for line in ts.strip().split('\n'):
        m = _re.match(r'\[(\d{2}:\d{2}:\d{2})\] (.*)', line)
        if m:
            parsed.append((m.group(1), m.group(2)))
    srt_blocks = []
    for i, (start, text) in enumerate(parsed):
        if i + 1 < len(parsed):
            end = parsed[i + 1][0]
        else:
            h, mi, s = map(int, start.split(':'))
            total = h * 3600 + mi * 60 + s + 5
            end = f"{total//3600:02d}:{(total%3600)//60:02d}:{total%60:02d}"
        srt_blocks.append(f"{i+1}\n{start},000 --> {end},000\n{text}\n")
    content = '\n'.join(srt_blocks)
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix='.srt', mode='w', encoding='utf-8')
    tmp.write(content); tmp.close()
    safe_title = ''.join(c for c in title if c.isalnum() or c in ' _-（）')
    return send_file(tmp.name, as_attachment=True,
                     download_name=f"{safe_title[:40]}.srt", mimetype='text/plain; charset=utf-8')


@app.route('/expand-playlist', methods=['POST'])
def expand_playlist():
    url = (request.get_json() or {}).get('url', '').strip()
    if not url:
        return jsonify({'error': '請提供網址'}), 400
    try:
        import yt_dlp
        ydl_opts = {'extract_flat': True, 'quiet': True, 'no_warnings': True, 'nocheckcertificate': True}
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
        entries = info.get('entries', [])
        items = [{'url': f"https://www.youtube.com/watch?v={e['id']}", 'title': e.get('title', '')}
                 for e in entries if e and e.get('id')]
        return jsonify({'items': items})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/expand-rss', methods=['POST'])
def expand_rss():
    data = request.get_json() or {}
    url = data.get('url', '').strip()
    limit = int(data.get('limit', 10))
    if not url:
        return jsonify({'error': '請提供網址'}), 400
    try:
        import urllib.request
        import xml.etree.ElementTree as ET
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=15) as resp:
            content = resp.read()
        root = ET.fromstring(content)
        items = []
        for item in root.findall('.//item')[:limit]:
            title = (item.findtext('title') or '').strip()
            enclosure = item.find('enclosure')
            pub_date = (item.findtext('pubDate') or '')[:16]
            if enclosure is not None:
                audio_url = enclosure.get('url', '')
                if audio_url:
                    items.append({'url': audio_url, 'title': title, 'date': pub_date})
        return jsonify({'items': items})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/history', methods=['GET'])
def get_history():
    history = load_history()
    q = request.args.get('q', '').strip().lower()
    if q:
        history = [h for h in history if
                   q in (h.get('title') or '').lower() or
                   q in (h.get('analysis', {}).get('topic') or '').lower() or
                   any(q in t.lower() for t in h.get('tags', []))]
    summaries = [{
        'id': h.get('id', ''),
        'saved_at': h.get('saved_at', ''),
        'title': h.get('title', ''),
        'youtube_url': h.get('youtube_url', ''),
        'upload_date': h.get('upload_date', ''),
        'processing_time': h.get('processing_time', ''),
        'topic': h.get('analysis', {}).get('topic', ''),
        'tags': h.get('tags', []),
    } for h in history]
    return jsonify(summaries)


@app.route('/history/<entry_id>', methods=['GET'])
def get_history_entry(entry_id):
    history = load_history()
    entry = next((h for h in history if h.get('id') == entry_id), None)
    if not entry:
        return jsonify({'error': '找不到紀錄'}), 404
    return jsonify(entry)


@app.route('/history/<entry_id>', methods=['PATCH'])
def update_history_entry(entry_id):
    data = request.get_json() or {}
    history = load_history()
    for h in history:
        if h.get('id') == entry_id:
            if 'tags' in data:
                h['tags'] = data['tags']
            break
    with open(HISTORY_FILE, 'w', encoding='utf-8') as f:
        json.dump(history, f, ensure_ascii=False, indent=2)
    return jsonify({'ok': True})


@app.route('/history/<entry_id>', methods=['DELETE'])
def delete_history_entry(entry_id):
    history = load_history()
    history = [h for h in history if h.get('id') != entry_id]
    with open(HISTORY_FILE, 'w', encoding='utf-8') as f:
        json.dump(history, f, ensure_ascii=False, indent=2)
    return jsonify({'ok': True})


@app.route('/config')
def config():
    use_cli = not GEMINI_API_KEY
    return jsonify({
        'ai_mode': 'cli' if use_cli else 'api',
        'ai_model': 'Gemini 2.5 Pro（CLI）' if use_cli else 'Gemini 2.0 Flash（API）',
        'ai_cost': '每天 1000 次 免費' if use_cli else '每天 1500 次 免費',
        'whisper_model': WHISPER_MODEL_DEFAULT,
    })


@app.route('/transcribe', methods=['POST'])
def transcribe():
    model_name = request.form.get('whisper_model', WHISPER_MODEL_DEFAULT)
    language = request.form.get('language', 'zh')
    gemini_key = request.form.get('gemini_key', '').strip() or GEMINI_API_KEY
    youtube_url = request.form.get('youtube_url', '').strip()
    custom_prompt = request.form.get('custom_prompt', '').strip()
    output_lang = request.form.get('output_lang', '繁體中文').strip() or '繁體中文'

    file_path = None
    file_title = ''

    if not youtube_url:
        if 'file' not in request.files or not request.files['file'].filename:
            return jsonify({'error': '請提供 YouTube 網址或上傳音訊檔案'}), 400
        file = request.files['file']
        if not allowed_file(file.filename):
            return jsonify({'error': '不支援的檔案格式'}), 400
        os.makedirs(UPLOAD_FOLDER, exist_ok=True)
        filename = secure_filename(file.filename)
        file_path = os.path.join(UPLOAD_FOLDER, filename)
        file.save(file_path)
        file_title = os.path.splitext(filename)[0]

    task_id = str(uuid.uuid4())
    tasks[task_id] = {
        'status': 'running',
        'step': 'start',
        'message': '開始處理...',
        'log': [],
        'result': None,
        'error': None,
        'title_hint': youtube_url or file_title,
    }

    t = threading.Thread(target=process_task, args=(
        task_id, youtube_url, file_path, file_title,
        model_name, language, gemini_key, custom_prompt, output_lang))
    t.daemon = True
    t.start()

    return jsonify({'task_id': task_id})


@app.route('/batch', methods=['POST'])
def batch():
    data = request.get_json()
    urls = [u.strip() for u in data.get('urls', []) if u.strip()]
    model_name = data.get('whisper_model', WHISPER_MODEL_DEFAULT)
    language = data.get('language', 'zh')
    gemini_key = (data.get('gemini_key') or '').strip() or GEMINI_API_KEY
    custom_prompt = (data.get('custom_prompt') or '').strip()
    output_lang = (data.get('output_lang') or '繁體中文').strip() or '繁體中文'

    if not urls:
        return jsonify({'error': '請提供至少一個 YouTube 網址'}), 400

    ensure_worker()
    task_ids = []
    for url in urls:
        task_id = str(uuid.uuid4())
        tasks[task_id] = {
            'status': 'queued',
            'step': 'queued',
            'message': '排隊等待中...',
            'log': [],
            'result': None,
            'error': None,
            'title_hint': url,
        }
        task_queue.put({
            'task_id': task_id,
            'youtube_url': url,
            'file_path': None,
            'file_title': '',
            'model_name': model_name,
            'language': language,
            'gemini_key': gemini_key,
            'custom_prompt': custom_prompt,
            'output_lang': output_lang,
        })
        task_ids.append(task_id)

    return jsonify({'task_ids': task_ids})


@app.route('/status/<task_id>')
def status(task_id):
    task = tasks.get(task_id)
    if not task:
        return jsonify({'error': '找不到任務'}), 404
    return jsonify({
        'status': task['status'],
        'step': task['step'],
        'message': task['message'],
        'log': task['log'],
        'result': task.get('result'),
        'error': task.get('error'),
    })


@app.route('/download-pdf', methods=['POST'])
def download_pdf():
    data = request.get_json()
    a = data.get('analysis') or {}
    title = data.get('title') or '影片摘要'

    pdfmetrics.registerFont(UnicodeCIDFont('STSong-Light'))
    FONT = 'STSong-Light'
    W, H = A4
    margin = 20 * mm
    usable_w = W - 2 * margin
    line_h = 6 * mm

    def wrap_text(text, font, size, max_w, c_obj):
        c_obj.setFont(font, size)
        words = list(text)
        lines, cur = [], ''
        for ch in words:
            test = cur + ch
            if c_obj.stringWidth(test, font, size) > max_w:
                lines.append(cur)
                cur = ch
            else:
                cur = test
        if cur:
            lines.append(cur)
        return lines

    try:
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix='.pdf')
        c = canvas.Canvas(tmp.name, pagesize=A4)

        def new_page():
            c.showPage()
            return H - margin

        def draw_section_title(y, text, size=13, color=(0.31, 0.27, 0.9)):
            if y < margin + line_h * 3:
                y = new_page()
            c.setFont(FONT, size)
            c.setFillColorRGB(*color)
            c.drawString(margin, y, text)
            y -= line_h * 1.4
            c.setFillColorRGB(0, 0, 0)
            return y

        def draw_text_block(y, text, size=10, indent=0, bullet=None):
            if not text:
                return y
            lines = wrap_text(text, FONT, size, usable_w - indent, c)
            for i, line in enumerate(lines):
                if y < margin + line_h:
                    y = new_page()
                c.setFont(FONT, size)
                c.setFillColorRGB(0.1, 0.1, 0.1)
                prefix = (bullet if bullet and i == 0 else ' ' * len(bullet)) if bullet else ''
                c.drawString(margin + indent, y, prefix + line)
                y -= line_h
            return y

        y = H - margin
        # 標題
        c.setFont(FONT, 16)
        c.setFillColorRGB(0.1, 0.1, 0.18)
        title_lines = wrap_text(title, FONT, 16, usable_w, c)
        for tl in title_lines:
            c.drawString(margin, y, tl); y -= line_h * 1.5
        # 基本資訊
        c.setFont(FONT, 9)
        c.setFillColorRGB(0.5, 0.5, 0.5)
        meta = f"發布時間：{data.get('upload_date') or '—'}  ｜  處理時間：{data.get('processing_time') or '—'}  ｜  語言：{data.get('detected_language') or '—'}"
        c.drawString(margin, y, meta); y -= line_h * 1.8
        # 分隔線
        c.setStrokeColorRGB(0.31, 0.27, 0.9)
        c.line(margin, y, W - margin, y); y -= line_h

        y = draw_section_title(y, '▌ 影片主題')
        y = draw_text_block(y, a.get('topic') or '—')
        y -= line_h * 0.5

        y = draw_section_title(y, '▌ 重點摘要')
        y = draw_text_block(y, a.get('summary') or '—')
        y -= line_h * 0.5

        y = draw_section_title(y, '▌ 關鍵資訊')
        for item in (a.get('key_info') or []):
            y = draw_text_block(y, item, indent=4*mm, bullet='・')
        y -= line_h * 0.5

        y = draw_section_title(y, '▌ 結論與行動建議')
        for item in (a.get('conclusion') or []):
            y = draw_text_block(y, item, indent=4*mm, bullet='▸')
        y -= line_h * 0.5

        y = draw_section_title(y, '▌ 完整逐字稿', color=(0.4, 0.4, 0.4))
        y = draw_text_block(y, data.get('transcript') or '—', size=9)

        c.save()
        safe_title = ''.join(ch for ch in title if ch.isalnum() or ch in ' _-（）')
        return send_file(tmp.name, as_attachment=True,
                         download_name=f"{safe_title[:40]}_摘要.pdf",
                         mimetype='application/pdf')
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/download-doc', methods=['POST'])
def download_doc():
    data = request.get_json()
    try:
        docx_path = generate_docx(data)
        safe_title = ''.join(c for c in (data.get('title') or '影片摘要')
                             if c.isalnum() or c in ' _-（）')
        return send_file(
            docx_path, as_attachment=True,
            download_name=f"{safe_title[:40]}_摘要.docx",
            mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document')
    except Exception as e:
        return jsonify({'error': str(e)}), 500


if __name__ == '__main__':
    os.makedirs(UPLOAD_FOLDER, exist_ok=True)
    app.run(host='0.0.0.0', port=5001, debug=False, use_reloader=False)
