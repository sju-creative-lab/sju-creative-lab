import streamlit as st
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
from datetime import datetime, timedelta, timezone
import pickle
import os
import ast
import base64
import traceback
import math
import time
import requests
import io
import json
import csv
import zipfile
import re
import xml.etree.ElementTree as ET
import streamlit.components.v1 as components
import html as _html
import threading
from concurrent.futures import ThreadPoolExecutor

# ==========================================
# NVIDIA Build API 설정 (OpenAI 호환 방식 - Streaming)
# ==========================================
NVIDIA_API_KEY = st.secrets.get("NVIDIA_API_KEY", "")
NVIDIA_MODEL = st.secrets.get("NVIDIA_MODEL", "nvidia/nemotron-3.5-lightning-30b-a3b")
NVIDIA_API_URL = "https://integrate.api.nvidia.com/v1/chat/completions"

def stream_nvidia_llm_messages(messages):
    """NVIDIA LLM API를 스트리밍 방식으로 호출하여 청크 단위로 반환하는 제너레이터"""
    if not NVIDIA_API_KEY:
        yield "NVIDIA_API_KEY가 Streamlit Secrets에 설정되지 않았습니다."
        return
    
    headers = {
        "Authorization": f"Bearer {NVIDIA_API_KEY}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream"
    }
    
    safe_messages, _detected_sensitive_types = sanitize_messages_for_external_ai(messages)
    payload = {
        "model": NVIDIA_MODEL,
        "messages": safe_messages,
        "stream": True,
        "max_tokens": 1024,
        "temperature": 0.5,
        "chat_template_kwargs": {"enable_thinking": False}
    }
    
    last_error = "알 수 없는 오류"
    for attempt in range(3):
        try:
            response = requests.post(NVIDIA_API_URL, headers=headers, json=payload, stream=True, timeout=60)
            if response.status_code == 200:
                for line in response.iter_lines():
                    if line:
                        decoded_line = line.decode('utf-8')
                        if decoded_line.startswith("data: "):
                            data_str = decoded_line[6:]
                            if data_str.strip() == "[DONE]":
                                break
                            try:
                                data_json = json.loads(data_str)
                                chunk = data_json["choices"][0]["delta"].get("content", "")
                                if chunk:
                                    yield chunk
                            except Exception:
                                pass
                return

            last_error = f"NVIDIA API 통신 에러 (코드 {response.status_code}): {response.text}"
            if response.status_code < 500 or attempt == 2:
                yield last_error
                return
            time.sleep(1.5 * (attempt + 1))
        except Exception as exc:
            last_error = f"NVIDIA API 호출 중 오류 발생: {type(exc).__name__}: {exc}"
            if attempt == 2:
                yield last_error
                return
            time.sleep(1.5 * (attempt + 1))


AI_EVIDENCE_LIMIT = 12000
AI_CHAT_HISTORY_LIMIT = 8
AI_CHAT_MESSAGE_LIMIT = 8000
AI_MAX_REMOTE_BYTES = 20 * 1024 * 1024


def _clip_text(value, limit=AI_EVIDENCE_LIMIT):
    text = str(value or "")
    if len(text) <= limit:
        return text
    return text[:limit] + "\n...[분석 가능한 범위까지만 표시됨]"

def _no_mermaid(text):
    """mermaid 코드 블록은 그림으로 그리지 않고 일반 코드로 표시합니다."""
    return str(text or "").replace("```mermaid", "```text")

SENSITIVE_AI_PATTERNS = [
    ("주민등록번호", re.compile(r"\b\d{6}[- ]?\d{7}\b")),
    ("전화번호", re.compile(r"(?<!\d)01[016789][- ]?\d{3,4}[- ]?\d{4}(?!\d)")),
    ("이메일", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("카드번호", re.compile(r"(?<!\d)\d{4}[- ]?\d{4}[- ]?\d{4}[- ]?\d{4}(?!\d)")),
    ("개인식별번호", re.compile(r"(?i)(학번|사번|계좌번호|주소)\s*[:=]\s*[^\n,;]+")),
    ("비밀키", re.compile(r"-----BEGIN [^-]+ PRIVATE KEY-----[\s\S]*?-----END [^-]+ PRIVATE KEY-----")),
    ("인증정보", re.compile(r"(?i)(api[_-]?key|access[_-]?token|secret[_-]?key|password|passwd|비밀번호|토큰)\s*[:=]\s*[^\s,;]+")),
]


def sanitize_sensitive_text(text):
    """외부 AI 전송 직전에 민감정보를 마스킹합니다. 원문은 반환하지 않습니다."""
    safe_text = str(text or "")
    detected = []
    for label, pattern in SENSITIVE_AI_PATTERNS:
        if pattern.search(safe_text):
            detected.append(label)
            if label == "인증정보":
                safe_text = pattern.sub(lambda match: f"{match.group(1)}: [외부전송차단]", safe_text)
            elif label == "개인식별번호":
                safe_text = pattern.sub(lambda match: f"{match.group(1)}: [개인정보마스킹]", safe_text)
            else:
                safe_text = pattern.sub("[민감정보마스킹]", safe_text)
    return safe_text, sorted(set(detected))


def sanitize_messages_for_external_ai(messages):
    """대화 이력 전체를 방어적으로 재검사한 뒤 NVIDIA API에 전달합니다."""
    safe_messages = []
    detected = []
    for message in messages:
        copied = dict(message)
        content = copied.get("content")
        if isinstance(content, str) and copied.get("role") != "system":
            copied["content"], found = sanitize_sensitive_text(content)
            detected.extend(found)
        safe_messages.append(copied)
    return safe_messages, sorted(set(detected))

def _file_ext(filename):
    return (os.path.splitext(str(filename or ""))[1] or "").lower()

def _normalize_drive_url(file_url):
    """드라이브 미리보기 링크를 직접 다운로드 링크로 바꿉니다."""
    url = str(file_url or "")
    if "drive.google.com" not in url:
        return url
    m = re.search(r"/d/([\w-]+)", url) or re.search(r"[?&]id=([\w-]+)", url)
    if m:
        return f"https://drive.google.com/uc?export=download&id={m.group(1)}"
    return url

def _download_file_bytes(file_url):
    """Google Drive 공유 링크를 포함해 원격 파일의 실제 바이트를 가져옵니다."""
    if not file_url or not str(file_url).startswith("http"):
        return None, "파일 URL이 없습니다."
    try:
        file_url = _normalize_drive_url(file_url)
        session = requests.Session()
        response = session.get(file_url, timeout=20)
        if response.status_code != 200:
            return None, f"파일 다운로드 실패 (HTTP {response.status_code})"

        # Google Drive의 바이러스 검사/대용량 다운로드 확인 페이지 처리
        if "Virus scan warning" in response.text or 'id="download-form"' in response.text:
            action_match = re.search(r'id="download-form"\s+action="([^"]+)"', response.text)
            id_match = re.search(r'name="id"\s+value="([^"]+)"', response.text)
            confirm_match = re.search(r'name="confirm"\s+value="([^"]+)"', response.text)
            uuid_match = re.search(r'name="uuid"\s+value="([^"]+)"', response.text)
            if action_match and id_match and confirm_match:
                download_url = action_match.group(1)
                if not download_url.startswith("http"):
                    download_url = "https://drive.google.com" + download_url
                params = {"id": id_match.group(1), "export": "download", "confirm": confirm_match.group(1)}
                if uuid_match:
                    params["uuid"] = uuid_match.group(1)
                response = session.get(download_url, params=params, cookies=response.cookies, timeout=30)
            else:
                response = session.get(file_url + "&confirm=t", cookies=response.cookies, timeout=30)

        content = response.content
        head = content[:300].lstrip().lower()
        if head.startswith(b"<!doctype html") or head.startswith(b"<html"):
            return None, "드라이브에서 파일 대신 웹페이지가 내려왔습니다. 파일의 공유 설정이 '링크가 있는 모든 사용자'인지 확인해 주세요."
        if len(content) > AI_MAX_REMOTE_BYTES:
            return None, f"파일이 너무 큽니다. AI 분석은 {AI_MAX_REMOTE_BYTES // (1024 * 1024)}MB 이하만 지원합니다."
        return content, ""
    except Exception as exc:
        return None, f"파일을 읽는 중 오류가 발생했습니다: {type(exc).__name__}"


# 대표 이미지 캐시: 서버 메모리에 보관하고(1시간, 실패는 1분), 여러 장을 동시에 내려받아 첫 화면 지연을 줄입니다.
_THUMB_CACHE = {}
_THUMB_LOCK = threading.Lock()
_THUMB_TTL = 3600
_THUMB_FAIL_TTL = 60
_THUMB_MAX = 300


def _drive_file_id(url):
    m = re.search(r"[?&]id=([\w-]+)", url) or re.search(r"/d/([\w-]+)", url)
    return m.group(1) if m else None


def _fetch_thumb_jpeg(file_url, max_w):
    from PIL import Image, ImageOps
    data = None
    fid = _drive_file_id(file_url) if "drive.google.com" in file_url else None
    if fid:  # 드라이브 썸네일 주소는 작은 이미지를 바로 줘서 원본 전체를 받는 것보다 훨씬 빠릅니다.
        try:
            r = requests.get(f"https://drive.google.com/thumbnail?id={fid}&sz=w{max_w}", timeout=8)
            if r.status_code == 200 and r.content and r.headers.get("content-type", "").startswith("image/"):
                data = r.content
        except Exception:
            data = None
    if not data:
        data, err = _download_file_bytes(file_url)
        if not data:
            raise ValueError(err or "이미지를 받지 못했습니다.")
    img = Image.open(io.BytesIO(data))
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        bg = Image.new("RGB", img.size, (255, 255, 255))
        bg.paste(img, mask=img.split()[-1])
        img = bg
    else:
        img = img.convert("RGB")
    if img.width > max_w:
        img = img.resize((max_w, max(1, int(img.height * max_w / img.width))))
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=82)
    return out.getvalue()


def _load_thumb_bytes(file_url, max_w=800):
    """대표 이미지를 JPEG(가로 max_w 이하)로 돌려줍니다. 실패하면 예외."""
    key = (file_url, max_w)
    now = time.time()
    with _THUMB_LOCK:
        hit = _THUMB_CACHE.get(key)
    if hit and now - hit[0] < (_THUMB_TTL if hit[1] else _THUMB_FAIL_TTL):
        if hit[1] is None:
            raise ValueError(hit[2])
        return hit[1]
    try:
        data = _fetch_thumb_jpeg(file_url, max_w)
    except Exception as exc:
        with _THUMB_LOCK:
            _THUMB_CACHE[key] = (time.time(), None, str(exc))
        raise
    with _THUMB_LOCK:
        _THUMB_CACHE[key] = (time.time(), data, "")
        if len(_THUMB_CACHE) > _THUMB_MAX:
            for old_key in sorted(_THUMB_CACHE, key=lambda k: _THUMB_CACHE[k][0])[:len(_THUMB_CACHE) - _THUMB_MAX]:
                _THUMB_CACHE.pop(old_key, None)
    return data


def _prefetch_thumbs(items, max_w=560):
    """보여줄 카드들의 대표 이미지를 한꺼번에(동시에) 미리 받아 둡니다."""
    urls = []
    now = time.time()
    for it in items:
        entry = _get_thumb_entry(it)
        url = entry.get("file_url") if entry else None
        if not url or url in urls:
            continue
        with _THUMB_LOCK:
            hit = _THUMB_CACHE.get((url, max_w))
        if hit and now - hit[0] < (_THUMB_TTL if hit[1] else _THUMB_FAIL_TTL):
            continue
        urls.append(url)
    if not urls:
        return

    def _one(u):
        try:
            _load_thumb_bytes(u, max_w)
        except Exception:
            pass

    with ThreadPoolExecutor(max_workers=min(6, len(urls))) as ex:
        list(ex.map(_one, urls))


def _get_thumb_entry(item):
    for f in item.get("files", []) or []:
        if isinstance(f, dict) and f.get("is_thumb"):
            return f
    return None


def _render_thumb(item, width="stretch"):
    """대표 이미지를 고정 크기(높이 180px) 상자에 꽉 채워 보여줍니다. 없거나 읽을 수 없으면 같은 크기의 빈 상자를 그립니다."""
    entry = _get_thumb_entry(item)
    msg = "대표 이미지 없음"
    if entry and entry.get("file_url"):
        try:
            img_b64 = base64.b64encode(_load_thumb_bytes(entry.get("file_url"), 560)).decode("ascii")
            st.markdown(f"<div class='thumb-box'><img src='data:image/jpeg;base64,{img_b64}' alt=''></div>", unsafe_allow_html=True)
            return True
        except Exception as exc:
            msg = f"이미지를 불러오지 못했습니다 ({_html.escape(str(exc)[:60])})"
    st.markdown(f"<div class='thumb-box'>{msg}</div>", unsafe_allow_html=True)
    return False


_ISO_DT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")


def _normalize_dt_str(value):
    """구글 시트가 돌려주는 ISO 날짜(2026-12-04T05:25:00.000Z)를 한국 시간 'YYYY-MM-DD HH:MM'으로 바꿉니다."""
    if not isinstance(value, str) or not _ISO_DT_RE.match(value.strip()):
        return value
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(KST)
        return dt.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return value


def _fmt_text(text):
    """사용자가 입력한 글을 안전하게 이스케이프하고, 줄바꿈을 화면에서도 그대로 보이게 합니다."""
    return _html.escape(str(text or "")).replace("\r\n", "\n").replace("\n", "<br>")


@st.dialog("대표 이미지", width="large")
def show_thumb_dialog(item_id):
    item = next((p for p in st.session_state['app_data']['repository'] if str(p['id']) == str(item_id)), None)
    if item is None:
        st.info("산출물을 찾을 수 없어요.")
        return
    entry = _get_thumb_entry(item)
    try:
        st.image(_load_thumb_bytes(entry.get("file_url"), 1600), width="stretch")
    except Exception as exc:
        st.warning(f"이미지를 불러오지 못했어요. ({str(exc)[:60]})")
    st.markdown(f"**{_html.escape(str(item['title']))}**")
    if item.get("desc"):
        st.markdown(f"<p class='repo-desc'>{_fmt_text(item['desc'])}</p>", unsafe_allow_html=True)
    if st.button("상세 보기", key=f"thumb_dlg_open_{item['id']}", type="primary", width="stretch"):
        st.session_state["gallery_selected_id"] = item['id']
        st.rerun()


def _render_thumb_clickable(item, key_prefix):
    """대표 이미지를 보여주고, 이미지를 누르면 팝업으로 크게 보여줍니다."""
    with st.container(key=f"thumbwrap_{key_prefix}_{item['id']}"):
        shown = _render_thumb(item)
        if shown and st.button("크게 보기", key=f"thumbbtn_{key_prefix}_{item['id']}"):
            show_thumb_dialog(item['id'])


# ---- 버전 관리: 버전 정보는 files 목록의 각 파일 항목(version, version_note ...)에 함께 저장됩니다.
def _file_version(f):
    try:
        return int(f.get("version", 1))
    except Exception:
        return 1


def _item_files(item):
    """대표 이미지를 제외한 첨부파일 전체(모든 버전). 예전 단일 파일 데이터도 v1로 취급합니다."""
    files = [f for f in (item.get("files", []) or []) if isinstance(f, dict) and not f.get("is_thumb")]
    if not files and item.get("filename"):
        files = [{"filename": item["filename"], "file_url": item.get("file_url"), "file_data": item.get("file_data", b"")}]
    return files


def _latest_version(item):
    files = _item_files(item)
    return max([_file_version(f) for f in files], default=1)


def _files_of_version(item, v):
    return [f for f in _item_files(item) if _file_version(f) == v]


def _version_numbers(item):
    return sorted({_file_version(f) for f in _item_files(item)}, reverse=True) or [1]


def _version_meta(item, v):
    for f in _files_of_version(item, v):
        if f.get("version_date") or f.get("version_note") or f.get("version_author"):
            return f
    return {}


def _render_file_box(item, f_info, key_prefix):
    """파일 1개의 다운로드/미리보기 버튼 박스를 그립니다."""
    f_name = f_info.get("filename", "")
    file_ext = f_name.split('.')[-1].lower() if f_name else ''
    has_url = bool(f_info.get('file_url')) and str(f_info['file_url']).startswith("http")
    has_data = bool(f_info.get('file_data')) and len(f_info['file_data']) > 0
    with st.container(border=True):
        st.markdown(
            f"<div style='font-size:13px; font-weight:600; text-overflow:ellipsis; overflow:hidden; white-space:nowrap; margin-bottom:6px;' title='{_html.escape(f_name)}'>{_html.escape(f_name)}</div>",
            unsafe_allow_html=True
        )
        c1, c2 = st.columns(2)
        with c1:
            if has_url:
                st.link_button("다운로드", url=f_info['file_url'], width="stretch")
            elif has_data:
                st.download_button("다운로드", data=f_info['file_data'], file_name=f_name, key=f"{key_prefix}_dl", width="stretch")
            else:
                st.button("만료", disabled=True, key=f"{key_prefix}_dl", width="stretch")
        with c2:
            if file_ext in ['html', 'htm', 'py', 'txt', 'csv', 'json', 'js', 'css', 'md'] and (has_url or has_data):
                if st.button("미리보기", key=f"{key_prefix}_pv", width="stretch"):
                    show_preview_modal(f_name, f_info.get('file_url'), f_info.get('file_data'))


def _xml_text_from_zip(zf, member_names):
    texts = []
    for member in member_names:
        try:
            root = ET.fromstring(zf.read(member))
            for elem in root.iter():
                if elem.tag.endswith('}t') and elem.text:
                    texts.append(elem.text)
        except Exception:
            continue
    return "\n".join(texts)


def _json_structure(value, path="$", depth=0, max_depth=4):
    if depth > max_depth:
        return {"path": path, "type": type(value).__name__, "note": "중첩 구조가 깊어 여기까지 확인"}
    if isinstance(value, dict):
        return {
            "path": path,
            "type": "object",
            "keys": list(value.keys())[:50],
            "children": [_json_structure(v, f"{path}.{k}", depth + 1, max_depth) for k, v in list(value.items())[:20]]
        }
    if isinstance(value, list):
        return {
            "path": path,
            "type": "array",
            "length": len(value),
            "item_structure": _json_structure(value[0], f"{path}[0]", depth + 1, max_depth) if value else None
        }
    return {"path": path, "type": type(value).__name__}


def _excel_cell_value(cell, shared_strings):
    """openpyxl 없이 XLSX/XLSM 셀 값을 읽습니다."""
    cell_type = cell.attrib.get("t", "")
    if cell_type == "inlineStr":
        return "".join((node.text or "") for node in cell.iter() if node.tag.endswith("}t"))

    value_node = next((node for node in cell if node.tag.endswith("}v")), None)
    formula_node = next((node for node in cell if node.tag.endswith("}f")), None)
    value = value_node.text if value_node is not None and value_node.text is not None else ""

    if cell_type == "s":
        try:
            value = shared_strings[int(value)]
        except (ValueError, IndexError):
            pass
    elif cell_type == "b":
        value = "TRUE" if value == "1" else "FALSE"

    if formula_node is not None and formula_node.text:
        return f"={formula_node.text}" + (f" [{value}]" if value else "")
    return value


def _analyze_excel_zip(file_bytes, filename):
    """XLSX/XLSM을 Excel 엔진 없이 ZIP/XML 구조로 읽는 fallback입니다."""
    ns_main = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    ns_rel = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    ns_pkg_rel = "{http://schemas.openxmlformats.org/package/2006/relationships}"

    with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
        names = set(zf.namelist())
        workbook_name = "xl/workbook.xml"
        rels_name = "xl/_rels/workbook.xml.rels"
        if workbook_name not in names:
            raise ValueError("Excel workbook.xml을 찾을 수 없습니다.")

        shared_strings = []
        if "xl/sharedStrings.xml" in names:
            shared_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for item in shared_root.findall(f"{ns_main}si"):
                shared_strings.append("".join((node.text or "") for node in item.iter() if node.tag.endswith("}t")))

        rel_targets = {}
        if rels_name in names:
            rel_root = ET.fromstring(zf.read(rels_name))
            for rel in rel_root:
                rel_id = rel.attrib.get("Id")
                target = rel.attrib.get("Target", "")
                if rel_id and target:
                    target = target.lstrip("/")
                    if not target.startswith("xl/"):
                        target = "xl/" + target
                    rel_targets[rel_id] = target

        workbook_root = ET.fromstring(zf.read(workbook_name))
        sheets = workbook_root.find(f"{ns_main}sheets")
        sheet_reports = []
        for sheet in list(sheets or [])[:20]:
            sheet_name = sheet.attrib.get("name", "이름 없는 시트")
            rel_id = sheet.attrib.get(f"{ns_rel}id", "")
            sheet_path = rel_targets.get(rel_id)
            if not sheet_path or sheet_path not in names:
                sheet_no = re.search(r"(\d+)$", rel_id)
                sheet_path = f"xl/worksheets/sheet{sheet_no.group(1)}.xml" if sheet_no else ""
            if not sheet_path or sheet_path not in names:
                sheet_reports.append(f"[시트: {sheet_name}] 시트 XML을 찾지 못했습니다.")
                continue

            root = ET.fromstring(zf.read(sheet_path))
            rows = []
            for row in root.iter(f"{ns_main}row"):
                cells = {}
                for cell in row.findall(f"{ns_main}c"):
                    ref = cell.attrib.get("r", "")
                    col = re.match(r"[A-Z]+", ref)
                    col_key = col.group(0) if col else str(len(cells) + 1)
                    cells[col_key] = _excel_cell_value(cell, shared_strings)
                if cells:
                    rows.append(cells)
                if len(rows) >= 8:
                    break

            columns = []
            for row in rows:
                for key in row:
                    if key not in columns:
                        columns.append(key)
            sample_lines = [" | ".join(str(row.get(col, "")) for col in columns) for row in rows]
            sheet_reports.append(
                f"[시트: {sheet_name}] 확인된 샘플 행={len(rows):,}, 열={len(columns):,}\n"
                f"열 위치: {', '.join(columns) if columns else '없음'}\n"
                f"샘플:\n" + ("\n".join(sample_lines) if sample_lines else "데이터 행을 찾지 못했습니다.")
            )

        macro_note = "매크로 바이너리(vbaProject.bin) 포함" if "xl/vbaProject.bin" in names else "매크로 바이너리 없음"
        report = (
            f"Excel 통합문서 XML 구조를 직접 확인했습니다.\n"
            f"시트 수: {len(list(sheets or [])):,}\n"
            f"{macro_note}\n\n" + "\n\n".join(sheet_reports)
        )
        return report


def analyze_file_bytes(file_bytes, filename="", mime_type=""):
    """코드 여부와 무관하게 파일 형식, 구조, 확인 가능한 내용을 추출합니다."""
    ext = _file_ext(filename)
    size = len(file_bytes or b"")
    facts = [f"파일명: {filename or '이름 없음'}", f"확장자: {ext or '없음'}", f"크기: {size:,} bytes"]
    if mime_type:
        facts.append(f"MIME 타입: {mime_type}")

    evidence = []
    structure = ""
    warnings = []

    try:
        if ext in [".csv", ".tsv"]:
            raw = file_bytes.decode("utf-8-sig", errors="replace")
            sample = raw[:4096]
            delimiter = "\t" if ext == ".tsv" else ","
            if ext == ".csv":
                try:
                    delimiter = csv.Sniffer().sniff(sample).delimiter
                except Exception:
                    pass
            df = pd.read_csv(io.BytesIO(file_bytes), sep=delimiter, engine="python")
            facts.extend([f"행 수: {len(df):,}", f"열 수: {len(df.columns):,}", f"구분자: {repr(delimiter)}"])
            structure = "열 목록: " + ", ".join(map(str, df.columns.tolist()))
            structure += "\n자료형: " + ", ".join(f"{c}={t}" for c, t in df.dtypes.items())
            nulls = df.isna().sum()
            nonzero_nulls = [f"{c}={int(v)}" for c, v in nulls.items() if v]
            if nonzero_nulls:
                structure += "\n결측치: " + ", ".join(nonzero_nulls[:30])
            evidence.append("앞부분 샘플:\n" + df.head(8).to_string(index=False))

        elif ext in [".xlsx", ".xlsm"]:
            # openpyxl이 없어도 XLSX/XLSM은 ZIP/XML로 구조와 샘플 데이터를 확인합니다.
            try:
                excel_report = _analyze_excel_zip(file_bytes, filename)
                with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
                    workbook_root = ET.fromstring(zf.read("xl/workbook.xml"))
                    sheet_nodes = workbook_root.findall("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}sheets/{http://schemas.openxmlformats.org/spreadsheetml/2006/main}sheet")
                    facts.append(f"시트 수: {len(sheet_nodes):,}")
                    facts.append("읽기 방식: Excel 엔진 없이 내부 XML 직접 분석")
                    if "xl/vbaProject.bin" in zf.namelist():
                        facts.append("매크로 포함: 예 (vbaProject.bin 확인)")
                structure = "Excel 통합문서의 시트·셀·수식·매크로 포함 여부를 확인했습니다."
                evidence.append(excel_report)
            except Exception as exc:
                # 환경에 Excel 엔진이 설치된 경우에는 pandas 방식으로 한 번 더 시도합니다.
                try:
                    excel = pd.ExcelFile(io.BytesIO(file_bytes))
                    facts.append(f"시트 수: {len(excel.sheet_names):,}")
                    facts.append("시트명: " + ", ".join(excel.sheet_names))
                    sheet_parts = []
                    for sheet in excel.sheet_names[:20]:
                        sheet_df = pd.read_excel(excel, sheet_name=sheet)
                        sheet_parts.append(
                            f"[시트: {sheet}] 행={len(sheet_df):,}, 열={len(sheet_df.columns):,}\n"
                            f"열 목록: {', '.join(map(str, sheet_df.columns.tolist()))}\n"
                            f"샘플:\n{sheet_df.head(5).to_string(index=False)}"
                        )
                    structure = "엑셀 통합문서이며 시트별 표 구조를 확인했습니다."
                    evidence.append("\n\n".join(sheet_parts))
                except Exception as fallback_exc:
                    warnings.append(f"Excel 구조 분석 실패: {type(exc).__name__}; 대체 분석도 실패: {type(fallback_exc).__name__}")
                    structure = "Excel 파일 형식과 기본 바이트 정보까지만 확인했습니다."

        elif ext == ".xls":
            try:
                excel = pd.ExcelFile(io.BytesIO(file_bytes))
                facts.append(f"시트 수: {len(excel.sheet_names):,}")
                facts.append("시트명: " + ", ".join(excel.sheet_names))
                sheet_parts = []
                for sheet in excel.sheet_names[:20]:
                    sheet_df = pd.read_excel(excel, sheet_name=sheet)
                    sheet_parts.append(
                        f"[시트: {sheet}] 행={len(sheet_df):,}, 열={len(sheet_df.columns):,}\n"
                        f"열 목록: {', '.join(map(str, sheet_df.columns.tolist()))}\n"
                        f"샘플:\n{sheet_df.head(5).to_string(index=False)}"
                    )
                structure = "구형 Excel 통합문서이며 시트별 표 구조를 확인했습니다."
                evidence.append("\n\n".join(sheet_parts))
            except Exception as exc:
                warnings.append("구형 .xls 형식은 xlrd 엔진이 필요하여 현재 구조를 확인하지 못했습니다.")
                warnings.append(f"분석 오류 유형: {type(exc).__name__}")
                structure = "구형 Excel 바이너리 형식으로 식별했습니다."

        elif ext == ".json":
            raw = file_bytes.decode("utf-8-sig", errors="replace")
            parsed = json.loads(raw)
            structure_obj = _json_structure(parsed)
            facts.append(f"최상위 자료형: {type(parsed).__name__}")
            if isinstance(parsed, dict):
                facts.append(f"최상위 키 수: {len(parsed):,}")
            elif isinstance(parsed, list):
                facts.append(f"최상위 배열 길이: {len(parsed):,}")
            structure = "JSON 구조:\n" + json.dumps(structure_obj, ensure_ascii=False, indent=2)
            evidence.append("일부 데이터:\n" + json.dumps(parsed, ensure_ascii=False, indent=2, default=str)[:7000])

        elif ext in [".docx", ".pptx"]:
            with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
                names = zf.namelist()
                if ext == ".docx":
                    parts = [n for n in names if n == "word/document.xml"]
                    label = "Word 문서"
                else:
                    parts = sorted(n for n in names if n.startswith("ppt/slides/slide") and n.endswith(".xml"))
                    label = "PowerPoint 프레젠테이션"
                extracted = _xml_text_from_zip(zf, parts)
                facts.append(f"{label} 내부 XML 구조 확인")
                facts.append(f"텍스트 추출 길이: {len(extracted):,}자")
                structure = f"{label}이며 ZIP/XML 기반 문서 구조입니다."
                evidence.append("추출 가능한 텍스트:\n" + (extracted or "텍스트를 추출하지 못했습니다."))

        elif ext == ".pdf":
            extracted = ""
            page_count = None
            pdf_reader = None
            try:
                from pypdf import PdfReader
                pdf_reader = PdfReader(io.BytesIO(file_bytes))
            except Exception:
                try:
                    from PyPDF2 import PdfReader
                    pdf_reader = PdfReader(io.BytesIO(file_bytes))
                except Exception:
                    pass
            if pdf_reader is not None:
                page_count = len(pdf_reader.pages)
                extracted = "\n".join((p.extract_text() or "") for p in pdf_reader.pages[:20])
                facts.append(f"페이지 수: {page_count:,}")
                structure = "PDF 문서이며 페이지 단위 텍스트 구조를 확인했습니다."
                evidence.append("추출 가능한 텍스트:\n" + (extracted or "텍스트를 추출하지 못했습니다."))
            else:
                structure = "PDF 파일이지만 현재 실행 환경에서 페이지 텍스트 추출 모듈을 사용할 수 없습니다."
                warnings.append("PDF 내용은 확인하지 못했으므로 내용에 대한 판단을 하지 않습니다.")

        elif ext in [".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"]:
            try:
                from PIL import Image
                image = Image.open(io.BytesIO(file_bytes))
                facts.extend([f"이미지 형식: {image.format}", f"해상도: {image.width} x {image.height}", f"색상 모드: {image.mode}"])
                structure = "이미지 파일이며 픽셀·해상도·색상 메타데이터를 확인했습니다."
                warnings.append("이미지 안의 글자나 시각적 의미는 별도 OCR/비전 분석 없이는 단정하지 않습니다.")
            except Exception:
                structure = "이미지 파일로 식별했지만 이미지 메타데이터를 읽지 못했습니다."

        else:
            text = file_bytes.decode("utf-8-sig", errors="replace")
            lines = text.splitlines()
            facts.extend([f"문자 수: {len(text):,}", f"줄 수: {len(lines):,}"])
            structure = f"일반 텍스트 파일이며 줄 단위 내용 구조를 확인했습니다."
            evidence.append(text)
            if not text.strip():
                warnings.append("텍스트 내용이 비어 있어 내용 분석을 하지 않습니다.")

    except Exception as exc:
        warnings.append(f"파일 구조를 읽는 중 {type(exc).__name__} 오류가 발생했습니다.")
        structure = "파일 형식은 확장자와 기본 메타데이터까지만 확인했습니다."

    report = "[확인된 파일 정보]\n- " + "\n- ".join(facts)
    report += "\n\n[확인된 구조]\n" + (structure or "구조를 확인하지 못했습니다.")
    if warnings:
        report += "\n\n[분석 한계]\n- " + "\n- ".join(warnings)
    if evidence:
        report += "\n\n[확인된 내용 일부]\n" + "\n\n".join(evidence)
    return _clip_text(report)


def get_file_text_content(file_url, filename=""):
    file_bytes, error = _download_file_bytes(file_url)
    if not file_bytes:
        return f"[파일 읽기 결과]\n{error}"
    return analyze_file_bytes(file_bytes, filename)


def _build_ai_guardrail_system(role_description):
    return f"""{role_description}
반드시 다음 원칙을 지키세요.
- 입력에 실제로 포함된 정보와 확인 가능한 파일 구조만 근거로 답합니다.
- 파일을 읽지 못했거나 정보가 부족한 부분은 '확인 불가'라고 표시합니다.
- 파일 형식만 보고 내용이나 오류를 추측하지 않습니다.
- 코드가 아닌 표, JSON, 문서, 프레젠테이션, 이미지도 먼저 형식과 구조를 설명한 뒤 분석합니다.
- 사용자가 한눈에 이해하도록 제목, 핵심 요약, 우선순위, 근거, 확인 필요 사항을 Markdown으로 구분합니다.
- 사용자가 요청하지 않으면 Mermaid 다이어그램(```mermaid)을 쓰지 않습니다.
- 확인되지 않은 내용으로 '추정/예상' 항목을 만들지 않습니다."""


def _split_ai_feedback_sections(text):
    """AI Markdown 답변을 제목별 섹션으로 나눠 UI에서 접어 표시합니다."""
    raw = str(text or "").strip()
    matches = list(re.finditer(r"(?m)^#{2,4}\s+(.+?)\s*$", raw))
    if not matches:
        if not raw:
            return []
        return [("한눈에 보는 결론", _clip_text(raw, 900)), ("전체 분석 내용", raw)]

    sections = []
    first_body = raw[:matches[0].start()].strip()
    if first_body:
        sections.append(("요약", first_body))
    for idx, match in enumerate(matches):
        title = match.group(1).strip().replace("**", "")
        body_start = match.end()
        body_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw)
        body = raw[body_start:body_end].strip()
        sections.append((title, body))
    return sections


def render_ai_feedback_card(feedback_text, feedback_time):
    """AI 피드백은 요약을 먼저 보여주고 세부 내용은 섹션별 expander로 표시합니다."""
    sections = _split_ai_feedback_sections(feedback_text)
    if not sections:
        return

    summary_index = next((i for i, (title, _) in enumerate(sections) if "한눈에" in title or title == "요약"), 0)
    summary_title, summary_body = sections[summary_index]

    with st.container(border=True):
        st.markdown(
            f"<div style='display:flex; align-items:center; gap:8px; margin-bottom:8px;'>"
            f"<span style='background-color:var(--foreground); color:var(--background); font-size:10px; font-weight:700; padding:3px 8px; border-radius:999px; letter-spacing:0.05em; font-family:var(--font-mono);'>AI ASSISTANT</span>"
            f"<span style='color:var(--muted-foreground); font-size:11px; font-family:var(--font-mono);'>{feedback_time}</span>"
            f"</div>",
            unsafe_allow_html=True
        )
        st.markdown("#### 한눈에 보는 결론")
        st.markdown(_no_mermaid(_clip_text(summary_body, 900)))

        detail_sections = [section for i, section in enumerate(sections) if i != summary_index and section[1].strip()]
        if detail_sections:
            st.caption(f"세부 분석 {len(detail_sections)}개 항목 · 필요한 항목을 눌러 확인하세요.")
            for title, body in detail_sections:
                expanded = "주요 발견" in title
                with st.expander(title, expanded=expanded):
                    st.markdown(_no_mermaid(body))


def generate_ai_followup_stream(title, desc, ai_feedback, user_comment):
    """사용자의 AI 피드백 댓글에 대해 맥락을 유지한 후속 답변을 생성합니다."""
    user_p = f"""프로젝트에 대한 AI 분석 결과와 사용자의 후속 의견이 있습니다.

## 프로젝트
- 프로젝트명: {title}
- 설명: {desc or '(설명 없음)'}

## 직전 AI 분석 피드백
{_clip_text(ai_feedback, 9000)}

## 사용자의 후속 의견
{_clip_text(user_comment, 3000)}

사용자의 의견을 정확히 반영하여 맞춤형으로 답변해 주세요.
답변 형식:
### 의견 반영 결과
- 사용자의 의견을 어떻게 이해했는지

### 맞춤형 답변
- 직전 AI 분석 중 어떤 부분과 연결되는지
- 추가로 권장하는 조치 또는 수정 방향

### 확인이 필요한 사항
- 제공된 내용만으로 판단할 수 없는 부분

파일이나 대화에 없는 내용은 추측하지 말고 '확인 불가'라고 표시하세요."""
    messages = [
        {"role": "system", "content": _build_ai_guardrail_system("당신은 대학 행정 자동화 및 개발 프로젝트의 후속 상담을 담당하는 AI 어시스턴트입니다.")},
        {"role": "user", "content": user_p}
    ]
    return stream_nvidia_llm_messages(messages)


def generate_ai_feedback_stream(title, desc, file_url=None, filename="", files=None):
    file_evidence = []
    source_files = files or ([{"file_url": file_url, "filename": filename}] if file_url else [])
    for file_info in source_files[:10]:
        current_url = file_info.get("file_url")
        current_name = file_info.get("filename", "")
        if current_url:
            file_evidence.append(f"### {current_name}\n{get_file_text_content(current_url, current_name)}")
        elif file_info.get("file_data"):
            file_evidence.append(f"### {current_name}\n{analyze_file_bytes(file_info['file_data'], current_name)}")
    evidence_text = "\n\n".join(file_evidence) or "첨부 파일을 읽을 수 있는 근거가 없습니다. 파일 내용에 대해서는 판단하지 마세요."

    user_p = f"""다음 산출물을 사실 기반으로 분석해 주세요.

## 산출물 정보
- 프로젝트명: {title}
- 설명: {desc or '(설명 없음)'}

## 파일별 확인 결과
{_clip_text(evidence_text, 30000)}

## 답변 형식
### 한눈에 보는 결론
- 상태: 확인된 내용만으로 '양호', '보완 필요', '판단 보류' 중 하나를 선택
- 핵심 요약: 2~3줄

### 파일 구조와 확인 범위
- 파일 형식과 내부 구조
- 실제로 확인한 데이터/내용
- 읽지 못한 범위가 있다면 명시

### 주요 발견
- 근거가 있는 항목만 작성

### 우선순위별 개선 제안
1. 즉시 확인/수정
2. 다음 개선
3. 운영 시 점검

### 확인이 필요한 사항
- 파일에서 확인되지 않아 결론을 낼 수 없는 사항

각 항목은 짧은 문장과 bullet로 작성하고, 추측성 표현은 결론처럼 쓰지 마세요."""
    messages = [
        {"role": "system", "content": _build_ai_guardrail_system("당신은 대학 행정 및 교육 혁신을 지원하는 전문 AI 시니어 엔지니어이자 행정 자동화 컨설턴트입니다.")},
        {"role": "user", "content": user_p}
    ]
    return stream_nvidia_llm_messages(messages)


# ==========================================
# 0. 공통 설정 & GAS 연동 정보
# ==========================================
LOGO_IMAGE = "sj_signature04.png"
DATA_FILE = "app_data.pkl"
AUTO_LOGOUT_MINUTES = 30
KST = timezone(timedelta(hours=9))
PAGE_SIZE = 10
GAS_URL = st.secrets["GAS_URL"]
SECRET_KEY = st.secrets["SECRET_KEY"]

st.set_page_config(page_title="AI 교육혁신처 실험실 포털", layout="wide", initial_sidebar_state="expanded")


def now_kst():
    return datetime.now(KST)


def safe_show_logo(width=None, use_container_width=False):
    try:
        if os.path.exists(LOGO_IMAGE):
            if width:
                st.image(LOGO_IMAGE, width=width)
            else:
                st.image(LOGO_IMAGE, width="stretch" if use_container_width else "content")
        else:
            st.markdown(
                "<div style='text-align:center; padding:14px; border:1px dashed var(--border); "
                "border-radius:12px; color:var(--muted-foreground); font-size:12px;'>"
                "로고 이미지를 찾을 수 없습니다.<br>실험실에 파일을 업로드해 주세요."
                "</div>",
                unsafe_allow_html=True
            )
    except Exception as e:
        st.markdown(
            f"<div style='text-align:center; padding:14px; border:1px dashed var(--border); "
            f"border-radius:12px; color:var(--muted-foreground); font-size:12px;'>"
            f"로고 이미지를 불러오는 중 오류가 발생했습니다: {type(e).__name__}"
            f"</div>",
            unsafe_allow_html=True
        )


def upload_to_gdrive_and_get_link(uploaded_file):
    file_bytes = uploaded_file.getvalue()
    file_b64 = base64.b64encode(file_bytes).decode('utf-8')
    
    payload = {
        "secret_key": SECRET_KEY,
        "file_name": uploaded_file.name,
        "mime_type": uploaded_file.type if uploaded_file.type else "application/octet-stream",
        "file_b64": file_b64
    }
    
    response = requests.post(GAS_URL, json=payload, timeout=30)
    if response.status_code == 200:
        result = response.json()
        if result.get("success"):
            return result.get("file_url")
        else:
            raise Exception(f"업로드 에러: {result.get('error')}")
    else:
        raise Exception(f"서버 통신 실패 (상태 코드: {response.status_code})")


def delete_from_gdrive(file_url):
    if not file_url or "id=" not in file_url:
        return
        
    file_id = file_url.split("id=")[-1]
    payload = {
        "secret_key": SECRET_KEY,
        "action": "delete",
        "file_id": file_id
    }
    try:
        requests.post(GAS_URL, json=payload, timeout=10)
    except Exception as e:
        print(f"드라이브 파일 삭제 실패: {e}")


# ==========================================
# 1. DB 연동
# ==========================================
@st.cache_data(ttl=300, show_spinner=False)
def load_data():
    local_data = {
        "users_db": {
            "admin": {"password": "password1234", "dept": "시스템관리자", "manager": "관리자", "approved": True, "role": "admin", "survey_completed": True}
        },
        "repository": [],
        "categories": ["전체", "교무처", "학생처", "총무처", "기획처", "단과대학", "기타"],
        "deleted_ids": [],
        "survey": [],
        "timeline_log": []
    }

    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, "rb") as f:
            loaded = pickle.load(f)
            if isinstance(loaded, dict):
                local_data.update(loaded)

    if 'deleted_ids' not in local_data or local_data['deleted_ids'] is None:
        local_data['deleted_ids'] = []
    deleted_ids_set = set(local_data['deleted_ids'])

    if 'survey' not in local_data or local_data['survey'] is None:
        local_data['survey'] = []

    st.session_state['db_mode'] = "GAS Google Sheets"
    st.session_state['gsheets_debug_log'] = []
    st.session_state['gsheets_full_traceback'] = []

    def _log(msg, level="info"):
        st.session_state['gsheets_debug_log'].append((level, msg))

    try:
        res = requests.get(GAS_URL, params={"action": "read_all", "secret_key": SECRET_KEY}, timeout=30)
        if res.status_code == 200:
            result = res.json()
            if result.get("success"):
                _log("GAS 웹 앱을 통한 구글 시트 전체 동기화 성공")
                users_list = result.get("users", [])
                if users_list:
                    merged_users = {}
                    for row in users_list:
                        uid = str(row.get("ID", "")).strip()
                        if not uid or uid in deleted_ids_set:
                            continue
                        pw = str(row.get("Password", ""))
                        dept = str(row.get("Dept", ""))
                        manager = str(row.get("Manager", ""))
                        role_raw = str(row.get("Role", "user")).strip().lower()
                        role = "admin" if (role_raw == "admin" or uid == "admin") else "user"
                        raw_sc = row.get("SurveyCompleted", False)
                        survey_completed = str(raw_sc).strip().upper() in ['TRUE', '1', 'T', 'Y', 'YES'] if isinstance(raw_sc, str) else bool(raw_sc)
                        
                        if uid == "admin":
                            survey_completed = True
                            
                        merged_users[uid] = {
                            "password": pw, "dept": dept, "manager": manager,
                            "approved": True, "role": role, "survey_completed": survey_completed
                        }

                    for uid, uinfo in local_data['users_db'].items():
                        if uid not in deleted_ids_set and uid not in merged_users:
                            merged_users[uid] = uinfo

                    if "admin" not in merged_users:
                        merged_users["admin"] = {"password": "password1234", "dept": "시스템관리자", "manager": "관리자", "approved": True, "role": "admin", "survey_completed": True}
                    local_data['users_db'] = merged_users

                repo_list = result.get("repository", [])
                if repo_list:
                    parsed_repo = []
                    for s_item in repo_list:
                        if not s_item.get("id"):
                            continue
                        for col in ['feedbacks', 'issues', 'files']:
                            val = s_item.get(col, [])
                            if isinstance(val, str) and val.strip():
                                try:
                                    s_item[col] = ast.literal_eval(val)
                                except Exception:
                                    s_item[col] = []
                            elif not isinstance(val, list):
                                s_item[col] = []
                        if str(s_item.get('completed_at')) in ('', 'None', 'nan'):
                            s_item['completed_at'] = None
                        for _dc in ('date', 'completed_at'):
                            if s_item.get(_dc):
                                s_item[_dc] = _normalize_dt_str(s_item[_dc])
                        parsed_repo.append(s_item)
                    local_data['repository'] = parsed_repo

                cat_list = result.get("categories", [])
                if cat_list:
                    extracted = [str(c.get("category", "")).strip() for c in cat_list if c.get("category")]
                    if "전체" not in extracted:
                        extracted.insert(0, "전체")
                    local_data['categories'] = extracted

                survey_list = result.get("survey", [])
                if survey_list:
                    local_data['survey'] = [{k: _normalize_dt_str(v) for k, v in r.items()} if isinstance(r, dict) else r for r in survey_list]

                tl_list = result.get("timeline_log", [])
                if tl_list:
                    local_data['timeline_log'] = [{k: _normalize_dt_str(v) for k, v in r.items()} if isinstance(r, dict) else r for r in tl_list]
            else:
                _log(f"GAS 응답 오류: {result.get('error')}", "warn")
        else:
            _log(f"GAS 서버 응답 실패 (HTTP {res.status_code}) -> 로컬 캐시로 동작합니다.", "warn")
    except Exception as e:
        _log(f"시트 동기화 실패 (로컬 데이터 유지): {e}", "warn")

    return local_data


def save_data(data):
    with open(DATA_FILE, "wb") as f:
        pickle.dump(data, f)

    try:
        users_rows = []
        for uid, uinfo in data.get('users_db', {}).items():
            users_rows.append({
                "ID": uid,
                "Password": uinfo.get("password", ""),
                "Dept": uinfo.get("dept", ""),
                "Manager": uinfo.get("manager", ""),
                "Approved": bool(uinfo.get("approved", True)),
                "Role": uinfo.get("role", "user"),
                "SurveyCompleted": bool(uinfo.get("survey_completed", False))
            })

        repo_rows = []
        for r in data.get('repository', []):
            item_copy = dict(r)
            item_copy.pop('file_data', None)
            item_copy['feedbacks'] = str(item_copy.get('feedbacks', []))
            item_copy['issues'] = str(item_copy.get('issues', []))
            item_copy['files'] = str(item_copy.get('files', []))
            repo_rows.append(item_copy)

        cat_rows = [{"category": c} for c in data.get('categories', [])]

        payload = {
            "secret_key": SECRET_KEY,
            "action": "save_all",
            "users": users_rows,
            "repository": repo_rows,
            "categories": cat_rows,
            "survey": data.get('survey', []),
            "timeline_log": data.get('timeline_log', [])
        }

        res = requests.post(GAS_URL, json=payload, timeout=30)
        if res.status_code == 200 and res.json().get("success"):
            st.session_state['last_save_status'] = "success"
            load_data.clear()
        else:
            st.session_state['last_save_status'] = "fail"
            st.session_state.setdefault('gsheets_debug_log', []).append(("error", f"시트 저장 실패: {res.text}"))
    except Exception as e:
        st.session_state['last_save_status'] = "fail"
        st.session_state.setdefault('gsheets_debug_log', []).append(("error", f"GAS 통신 실패: {e}"))


# ==========================================
# 초기 로딩 스플래시 화면 렌더링 영역
# ==========================================
if 'app_data' not in st.session_state:
    splash_placeholder = st.empty()
    
    with splash_placeholder.container():
        splash_html = (
            "<style>"
            "[data-testid='stSidebar'], [data-testid='stHeader'] { display: none !important; }"
            ".stApp { background-color: #F8FAFC !important; }"
            "@keyframes fadeUp { from { opacity: 0; transform: translateY(20px); } to { opacity: 1; transform: translateY(0); } }"
            "@keyframes loadingBar { 0% { width: 0%; } 20% { width: 35%; } 50% { width: 65%; } 100% { width: 95%; } }"
            "</style>"
            "<div style='text-align: center; font-family: Pretendard, -apple-system, sans-serif; animation: fadeUp 0.8s cubic-bezier(0.2, 0.8, 0.2, 1) forwards;'>"
            "<h2 style='color: #0F172A; font-size: 26px; font-weight: 800; margin: 30px 0 10px 0; letter-spacing: -0.03em;'>AI 교육혁신처 실험실 포털</h2>"
            "<p style='color: #475569; font-size: 15px; margin: 0 0 50px 0; font-weight: 500; letter-spacing: -0.01em;'>대학 직원이 현장의 불편을 AI로 해결하는 실험 공간</p>"
            "<div style='width: 100%; max-width: 280px; margin: 0 auto;'>"
            "<div style='width: 100%; height: 4px; background-color: #E2E8F0; border-radius: 4px; overflow: hidden; margin-bottom: 14px;'>"
            "<div style='height: 100%; background: linear-gradient(90deg, #3182F6, #4D7CFF); border-radius: 4px; animation: loadingBar 2.5s cubic-bezier(0.4, 0, 0.2, 1) forwards;'></div>"
            "</div>"
            "<p style='color: #64748B; font-size: 13px; margin: 0; font-weight: 500;'>잠시만 기다려 주세요.</p>"
            "</div>"
            "</div>"
        )
        
        st.write("<br>"*5, unsafe_allow_html=True)
        c1, c2, c3 = st.columns(3)
        with c2:
            safe_show_logo(width="stretch")
        st.markdown(splash_html, unsafe_allow_html=True)
        st.write("<br>"*10, unsafe_allow_html=True)
        
    st.session_state['app_data'] = load_data()
    splash_placeholder.empty()

if 'logged_in' not in st.session_state:
    if "uid" in st.query_params and st.query_params["uid"] in st.session_state.get('app_data', {}).get('users_db', {}):
        st.session_state['logged_in'] = True
        uid = st.query_params["uid"]
        st.session_state['user_id'] = uid
        st.session_state['last_activity'] = now_kst()
        
        users_db = st.session_state.get('app_data', {}).get('users_db', {})
        uinfo = users_db.get(uid, {})
        if not bool(uinfo.get('survey_completed', False)):
            st.session_state['show_abnormal_popup'] = True
    else:
        st.session_state['logged_in'] = False

if 'filter_reset_counter' not in st.session_state:
    st.session_state['filter_reset_counter'] = 0

_reset_suffix = st.session_state['filter_reset_counter']
_cat_key = f"filter_category_{_reset_suffix}"
_sort_key = f"filter_sort_{_reset_suffix}"
_kw_key = f"filter_keyword_{_reset_suffix}"

if 'repo_page' not in st.session_state:
    st.session_state['repo_page'] = 1
if 'dashboard_page' not in st.session_state:
    st.session_state['dashboard_page'] = 1

if 'pending_signup' not in st.session_state:
    st.session_state['pending_signup'] = None
if 'show_signup_confirm' not in st.session_state:
    st.session_state['show_signup_confirm'] = False

# AI 챗봇 세션 상태 초기화
if 'ai_chat_history' not in st.session_state:
    st.session_state['ai_chat_history'] = [
        {"role": "assistant", "content": "안녕하세요. AI 어시스턴트예요. 대학 행정 자동화나 개발 관련 궁금증을 편하게 물어보세요."}
    ]


def get_display_name(user_id):
    clean_id = str(user_id).strip()
    if clean_id.endswith(".0"):
        clean_id = clean_id[:-2]
        
    users_db = st.session_state['app_data'].get('users_db', {})
    uinfo = users_db.get(clean_id, {})
    
    dept = (uinfo.get('dept') or '').strip()
    manager = (uinfo.get('manager') or '').strip()
    
    if manager:
        return manager
    elif dept:
        return dept
    else:
        return clean_id


def get_user_dept(user_id):
    users_db = st.session_state['app_data'].get('users_db', {})
    uinfo = users_db.get(user_id, {})
    dept = (uinfo.get('dept') or '').strip()
    return dept if dept else "기타"


def is_user_admin(user_id):
    if user_id == 'admin':
        return True
    users_db = st.session_state['app_data'].get('users_db', {})
    uinfo = users_db.get(user_id, {})
    return uinfo.get('role') == 'admin'


def ensure_category_exists(dept_name):
    cats = st.session_state['app_data'].get('categories', [])
    if dept_name and dept_name not in cats:
        cats.append(dept_name)
        st.session_state['app_data']['categories'] = cats


def record_timeline_completion(item):
    try:
        started = datetime.strptime(item['date'], "%Y-%m-%d %H:%M")
    except Exception:
        started = None
    completed = now_kst().replace(tzinfo=None)

    duration_hours = None
    if started is not None:
        duration_hours = round((completed - started).total_seconds() / 3600, 1)

    st.session_state['app_data'].setdefault('timeline_log', []).append({
        "id": item['id'],
        "title": item['title'],
        "category": item.get('category', '일반'),
        "author": item.get('author', ''),
        "started_at": item['date'],
        "completed_at": completed.strftime("%Y-%m-%d %H:%M"),
        "duration_hours": duration_hours
    })


def finalize_signup(pending):
    st.session_state['app_data']['users_db'][pending['id']] = {
        "password": pending['pw'],
        "dept": pending['dept'],
        "manager": pending['manager'],
        "approved": True,
        "role": "user",
        "survey_completed": False
    }
    if pending['id'] in st.session_state['app_data'].get('deleted_ids', []):
        st.session_state['app_data']['deleted_ids'].remove(pending['id'])
    ensure_category_exists(pending['dept'])
    save_data(st.session_state['app_data'])
    return st.session_state.get('last_save_status') != "fail"


# ==========================================
# 2. 커스텀 CSS & 자바스크립트 타이머
# ==========================================
def inject_timer_js():
    if 'last_activity' not in st.session_state:
        return
    expiry_time = st.session_state['last_activity'] + timedelta(minutes=AUTO_LOGOUT_MINUTES)
    expiry_timestamp = expiry_time.timestamp() * 1000
    components.html(f"""
        <script>
        const expiry = {expiry_timestamp};
        setInterval(function() {{
            const now = new Date().getTime();
            const distance = expiry - now;
            const elem = window.parent.document.getElementById('realtime-timer');
            if (distance < 0) {{
                if(elem) elem.innerHTML = "00:00";
            }} else {{
                const m = Math.floor((distance % (1000 * 60 * 60)) / (1000 * 60));
                const s = Math.floor((distance % (1000 * 60)) / 1000);
                if(elem) elem.innerHTML = (m < 10 ? "0" + m : m) + ":" + (s < 10 ? "0" + s : s);
            }}
        }}, 1000);
        </script>
    """, height=0)


def inject_design_system():
    st.markdown("""
    <style>
    @import url('https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/static/pretendard.css');

    /* 토스(TDS) 레퍼런스: 토스 블루 단일 강조색 · cool-grey 중립색 · 1px 헤어라인 · 평면 표면 · 그라디언트/리프트 없음.
       배경색(은은한 블루 톤)과 기능은 그대로 유지합니다. */
    :root {
        --background: #FFFFFF;
        --foreground: #191F28;
        --muted: #F2F4F6;
        --muted-foreground: #6B7684;
        --accent: #3182F6;
        --accent-strong: #1B64DA;
        --accent-weak: #E8F3FF;
        --accent-secondary: #3182F6;
        --accent-foreground: #FFFFFF;
        --border: #E5E8EB;
        --card: #FFFFFF;
        --ring: #3182F6;
        --grey-700: #4E5968;
        --grey-500: #8B95A1;
        --grey-300: #D1D6DB;
        --danger: #F04452;

        --font-display: 'Pretendard Variable', 'Pretendard', -apple-system, BlinkMacSystemFont, 'Apple SD Gothic Neo', 'Noto Sans KR', system-ui, sans-serif;
        --font-body: 'Pretendard Variable', 'Pretendard', -apple-system, BlinkMacSystemFont, 'Apple SD Gothic Neo', 'Noto Sans KR', system-ui, sans-serif;
        --font-mono: 'Pretendard Variable', 'Pretendard', -apple-system, BlinkMacSystemFont, system-ui, sans-serif;

        --shadow-sm: 0 1px 2px rgba(10,24,56,0.04), 0 1px 1px rgba(10,24,56,0.04);
        --shadow-md: 0 4px 12px rgba(10,24,56,0.06), 0 1px 2px rgba(10,24,56,0.04);
        --shadow-lg: 0 8px 20px rgba(10,24,56,0.08), 0 1px 2px rgba(10,24,56,0.04);
        --shadow-xl: 0 12px 32px rgba(10,24,56,0.10), 0 2px 6px rgba(10,24,56,0.06);
        --shadow-accent: 0 4px 12px rgba(49,130,246,0.18);
        --shadow-accent-lg: 0 8px 24px rgba(49,130,246,0.24);
    }

    html, body, .stApp, [class*="css"] {
        font-family: var(--font-body) !important;
        letter-spacing: -0.005em;
    }

    html { background-color: var(--background) !important; }
    html::before {
        content: "";
        position: fixed;
        top: 0; left: 0; right: 0; bottom: 0;
        z-index: -1;
        background-image:
            radial-gradient(circle at 15% 20%, rgba(0,82,255,0.07) 0%, transparent 45%),
            radial-gradient(circle at 85% 30%, rgba(77,124,255,0.07) 0%, transparent 45%),
            radial-gradient(circle at 50% 85%, rgba(0,82,255,0.05) 0%, transparent 50%);
        background-repeat: no-repeat;
        background-size: 200% 200%;
        background-position: 0% 0%, 100% 0%, 50% 100%;
    }

    .stApp { color: var(--foreground); background-color: transparent !important; }
    [data-testid="stSidebar"], [data-testid="stSidebar"] > div, [data-testid="stHeader"] { background-color: transparent !important; }

    h1, h2, h3 {
        font-family: var(--font-display) !important;
        font-weight: 700;
        letter-spacing: -0.02em;
        color: var(--foreground);
        line-height: 1.3;
    }
    h4, h5, h6 {
        font-family: var(--font-display) !important;
        font-weight: 700;
        letter-spacing: -0.015em;
        color: var(--foreground);
    }
    code, .mono-label { font-family: 'JetBrains Mono', ui-monospace, monospace !important; }

    ::-webkit-scrollbar { width: 8px; height: 8px; }
    ::-webkit-scrollbar-thumb { background: var(--grey-300); border-radius: 8px; }

    .gradient-text { color: var(--accent); display: inline-block; }

    .metric-card {
        background-color: var(--card);
        padding: 20px 22px;
        border-radius: 20px;
        border: 1px solid var(--border);
        margin-bottom: 15px;
        box-shadow: var(--shadow-sm);
    }
    .metric-card .label { font-size: 13px; color: var(--muted-foreground); font-weight: 600; }
    .metric-card .value { font-size: 28px; font-weight: 700; color: var(--foreground); font-variant-numeric: tabular-nums; letter-spacing: -0.02em; }
    .metric-card .sub { font-size: 12px; color: var(--muted-foreground); margin-top: 4px; }

    div[data-testid="stVerticalBlockBorderWrapper"] {
        border-radius: 20px !important;
        box-shadow: var(--shadow-sm);
        background-color: var(--card) !important;
        border: 1px solid var(--border) !important;
    }

    div[data-testid="stVerticalBlockBorderWrapper"]:has(.login-hero-inner) {
        border-radius: 24px !important;
        box-shadow: var(--shadow-xl) !important;
        padding: 12px 24px 24px 24px !important;
        margin-top: 24px;
        background-color: var(--card) !important;
    }
    .login-hero-inner { position: relative; }

    div[data-testid="stVerticalBlockBorderWrapper"]:has(.repo-card-inner) {
        border-radius: 20px !important;
        box-shadow: var(--shadow-sm) !important;
        padding: 22px 24px !important;
        margin-bottom: 16px;
        border: 1px solid var(--border) !important;
        transition: box-shadow 0.2s ease;
    }
    div[data-testid="stVerticalBlockBorderWrapper"]:has(.repo-card-inner):hover { box-shadow: var(--shadow-md) !important; }
    .repo-card-inner { position: relative; }

    div[data-testid="stVerticalBlockBorderWrapper"]:has(.board-wrapper-marker) {
        border-radius: 20px !important;
        box-shadow: var(--shadow-sm) !important;
        padding: 18px 20px !important;
        border: 1px solid var(--border) !important;
        background-color: var(--card) !important;
    }
    .board-wrapper-marker { position: relative; }

    .repo-title-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 10px; }
    .repo-title { font-size: 18px; font-weight: 700; color: var(--foreground); margin: 0; letter-spacing: -0.015em; line-height: 1.4; }

    .repo-meta-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin: 0 0 12px 0; }
    .repo-cat-badge {
        font-size: 12px; font-weight: 600; color: var(--accent);
        background: var(--accent-weak); padding: 3px 10px; border-radius: 999px; border: none;
    }
    .repo-author-badge { font-size: 13px; color: var(--muted-foreground); }
    .repo-desc { font-size: 15px; line-height: 1.6; color: var(--grey-700); margin: 6px 0 4px 0; word-break: keep-all; overflow-wrap: anywhere; }

    .gal-title { font-size: 16px; font-weight: 700; line-height: 1.4; height: 44.8px; margin: 16px 0 10px 0; color: var(--foreground);
        display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; letter-spacing: -0.015em; }
    .gal-meta { display: flex; gap: 6px; align-items: center; margin-bottom: 10px; height: 24px; }
    .gal-sub { font-size: 13px; color: var(--muted-foreground); height: 20px; margin-bottom: 14px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    div[data-testid="stImage"] { background: transparent !important; box-shadow: none !important; border-radius: 0 !important; margin: 0 !important; padding: 0 !important; }
    div[data-testid="stImage"] img { display: block; margin: 0 auto; background: transparent !important; }

    /* 갤러리 썸네일: 같은 비율로 잘라 보여주고, 투명 버튼을 덮어 눌러서 크게 볼 수 있게 함 */
    div[class*="st-key-thumbwrap_"] { position: relative; height: 180px; }
    .thumb-box { box-sizing: border-box; width: 100%; height: 180px; border-radius: 14px; overflow: hidden; background: var(--muted);
        display: flex; align-items: center; justify-content: center; text-align: center; color: var(--muted-foreground); font-size: 12px; }
    .thumb-box img { width: 100%; height: 100%; object-fit: cover; display: block; }
    div[class*="st-key-thumbwrap_"] div[data-testid="stImage"], div[class*="st-key-thumbwrap_"] div[data-testid="stImageContainer"], div[class*="st-key-thumbwrap_"] figure { width: 100% !important; max-width: 100% !important; }
    div[class*="st-key-thumbwrap_"] img { max-width: 100% !important; width: 100% !important; height: 180px; object-fit: cover; border-radius: 14px; }
    div[class*="st-key-thumbbtn_"] { position: absolute !important; top: 0; left: 0; width: 100%; height: 180px; z-index: 3; margin: 0 !important; }
    div[class*="st-key-thumbbtn_"] div[data-testid="stButton"] { width: 100%; height: 100%; }
    div[class*="st-key-thumbbtn_"] button { width: 100% !important; height: 100% !important; min-height: 0 !important; opacity: 0 !important; cursor: zoom-in !important; background: transparent !important; }
    div[class*="st-key-thumbwrap_"]:hover img { filter: brightness(0.96); }

    #realtime-timer-badge {
        background: var(--foreground); color: white; text-align: center; padding: 8px 0;
        font-weight: 600; font-size: 13px; border-radius: 12px; font-variant-numeric: tabular-nums;
    }

    .sidebar-brand-card {
        background: var(--muted); padding: 22px; border-radius: 20px; text-align: center; border: none;
    }
    .sidebar-brand-card .tag { font-size: 18px; font-weight: 700; padding: 8px 0; color: var(--accent); }

    /* 배지: 옅은 배경 + 시맨틱 텍스트색, 보더 없음 */
    .issue-badge-open, .proj-status-progress {
        display: inline-block; font-size: 12px; font-weight: 600; white-space: nowrap;
        background: var(--accent-weak); color: var(--accent); border: none; padding: 3px 10px; border-radius: 999px;
    }
    .issue-badge-done, .proj-status-done {
        display: inline-block; font-size: 12px; font-weight: 600; white-space: nowrap;
        background: #E6F6EC; color: #1B7F4B; border: none; padding: 3px 10px; border-radius: 999px;
    }
    .role-badge-admin {
        display: inline-block; font-size: 12px; font-weight: 600;
        background: var(--accent-weak); color: var(--accent); border: none; padding: 3px 10px; border-radius: 999px;
    }
    .role-badge-user {
        display: inline-block; font-size: 12px; font-weight: 600;
        background: var(--muted); color: var(--muted-foreground); border: none; padding: 3px 10px; border-radius: 999px;
    }

    .confirm-row { display: flex; justify-content: space-between; padding: 12px 0; border-bottom: 1px solid var(--border); font-size: 15px; }
    .confirm-row .k { color: var(--muted-foreground); font-weight: 500; }
    .confirm-row .v { color: var(--foreground); font-weight: 600; }

    /* 버튼: 보조 = grey-100 채움, 주요(primary/제출) = 토스 블루 채움, 눌림은 어둡게 */
    div[data-testid="stButton"] > button, div[data-testid="stDownloadButton"] > button, a[data-testid="stBaseLinkButton-secondary"] {
        border-radius: 12px !important;
        font-weight: 600 !important;
        min-height: 44px;
        background-color: var(--muted) !important;
        border: none !important;
        color: var(--foreground) !important;
        transition: background-color 0.15s ease, transform 0.12s ease !important;
    }
    div[data-testid="stButton"] > button:hover, div[data-testid="stDownloadButton"] > button:hover, a[data-testid="stBaseLinkButton-secondary"]:hover {
        background-color: var(--border) !important;
        color: var(--foreground) !important;
    }
    div[data-testid="stButton"] > button:active { transform: scale(0.98); }
    div[data-testid="stButton"] > button:disabled { opacity: 0.3; }
    div[data-testid="stButton"] > button[kind="primary"], div[data-testid="stButton"] > button[data-testid="stBaseButton-primary"], div[data-testid="stFormSubmitButton"] > button {
        background-color: var(--accent) !important;
        color: #FFFFFF !important;
        border: none !important;
        border-radius: 12px !important;
        font-weight: 700 !important;
        min-height: 48px;
        box-shadow: none;
        transition: background-color 0.15s ease, transform 0.12s ease !important;
    }
    div[data-testid="stButton"] > button[kind="primary"]:hover, div[data-testid="stFormSubmitButton"] > button:hover {
        background-color: var(--accent-strong) !important;
        color: #FFFFFF !important;
        box-shadow: none;
    }
    div[data-testid="stButton"] > button[kind="primary"] p, div[data-testid="stFormSubmitButton"] > button p { color: #FFFFFF !important; }
    div[data-testid="stFormSubmitButton"] > button:active { transform: scale(0.98); }

    /* 탭 / 분절 컨트롤 */
    div[data-baseweb="tab-list"] { gap: 6px; }
    button[data-baseweb="tab"] { border-radius: 8px 8px 0 0 !important; font-weight: 600; }
    div[data-baseweb="tab-highlight"] { background-color: var(--accent) !important; }
    button[data-baseweb="tab"][aria-selected="true"] { color: var(--accent) !important; }

    div[data-testid="stButtonGroup"] div[role="radiogroup"] { background: var(--muted); border-radius: 14px; padding: 4px; width: fit-content; gap: 2px; }
    div[data-testid="stButtonGroup"] button[data-variant="segmented_control"] { border: none !important; background: transparent !important; border-radius: 10px !important; min-height: 36px; color: var(--grey-700) !important; font-weight: 600; box-shadow: none !important; }
    div[data-testid="stButtonGroup"] button[data-variant="segmented_control"] p { color: var(--grey-700) !important; font-weight: 600; }
    div[data-testid="stButtonGroup"] button[data-variant="segmented_control"][aria-checked="true"] { background: #FFFFFF !important; box-shadow: var(--shadow-sm) !important; }
    div[data-testid="stButtonGroup"] button[data-variant="segmented_control"][aria-checked="true"] p { color: var(--foreground) !important; }

    /* 입력창: 회색 채움 → 포커스 시 흰 배경 + 1.5px 블루 */
    div[data-testid="stTextInput"] input, div[data-testid="stTextArea"] textarea, div[data-baseweb="select"] > div {
        border-radius: 12px !important;
        border: 1px solid var(--border) !important;
        background-color: var(--muted) !important;
        color: var(--foreground) !important;
    }
    div[data-testid="stTextInput"] input { min-height: 46px; }
    div[data-testid="stTextInput"] input:focus, div[data-testid="stTextArea"] textarea:focus {
        background-color: #FFFFFF !important;
        border-color: var(--accent) !important;
        box-shadow: 0 0 0 1px var(--accent) !important;
    }
    div[data-testid="stTextInput"] input::placeholder, div[data-testid="stTextArea"] textarea::placeholder { color: var(--grey-500) !important; opacity: 1 !important; }
    div[data-testid="stFileUploaderDropzone"] { background-color: var(--muted) !important; border: 1px dashed var(--grey-300) !important; border-radius: 14px !important; }
    div[data-testid="stExpander"] details { border-radius: 16px !important; border: 1px solid var(--border) !important; background: var(--card); }
    div[data-testid="stDialog"] div[role="dialog"] { border-radius: 24px !important; box-shadow: var(--shadow-xl) !important; }
    hr { border-color: var(--border) !important; }

    .board-table { width: 100%; border-collapse: collapse; background-color: var(--card); }
    .board-table th {
        text-align: left; font-size: 13px; font-weight: 600; color: var(--muted-foreground);
        border-bottom: 1px solid var(--border); padding: 12px 8px;
    }
    .board-table td { padding: 14px 8px; border-bottom: 1px solid var(--border); font-size: 15px; color: var(--foreground); vertical-align: middle; font-variant-numeric: tabular-nums; }
    .board-table tr:hover td { background-color: var(--muted); }
    .board-dept-badge {
        font-size: 12px; font-weight: 600; color: var(--accent);
        background: var(--accent-weak); padding: 3px 10px; border-radius: 999px; border: none; white-space: nowrap;
    }

    div[data-testid="stSpinner"] p { white-space: nowrap !important; }

    /* AI 어시스턴트 팝업: 토스식 말풍선 */
    .ai-intro-title { font-size: 20px; font-weight: 700; letter-spacing: -0.02em; color: var(--foreground); }
    .ai-intro-sub { font-size: 14px; color: var(--muted-foreground); margin: 4px 0 10px 0; }
    .ai-chip-ok { display: inline-block; font-size: 12px; font-weight: 600; color: var(--accent); background: var(--accent-weak); padding: 4px 12px; border-radius: 999px; margin-bottom: 10px; }
    div[class*="st-key-ai_chat_box"] { background: var(--muted); border-radius: 20px; padding: 6px 4px; }
    div[class*="st-key-ai_chat_box"] [data-testid="stChatMessage"] { background: transparent !important; padding: 6px 12px; gap: 0; width: 100%; justify-content: flex-start !important; align-items: flex-start; }
    div[class*="st-key-ai_chat_box"] [data-testid="stChatMessageAvatarUser"],
    div[class*="st-key-ai_chat_box"] [data-testid="stChatMessageAvatarAssistant"],
    div[class*="st-key-ai_chat_box"] [data-testid="stChatMessage"] > div:first-child:not([data-testid="stChatMessageContent"]) { display: none !important; }
    div[class*="st-key-ai_chat_box"] [data-testid="stChatMessageContent"] {
        background: #FFFFFF; border-radius: 18px 18px 18px 4px; padding: 12px 16px 14px !important; overflow: visible !important; max-width: 86%; width: fit-content !important; flex: 0 1 auto !important;
        box-shadow: var(--shadow-sm); font-size: 15px; line-height: 1.6; color: var(--foreground);
    }
    div[class*="st-key-ai_chat_box"] [data-testid="stChatMessageContent"] { margin: 0 auto 0 0 !important; }
    div[class*="st-key-ai_chat_box"] [data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarUser"]) { flex-direction: row !important; justify-content: flex-end !important; }
    div[class*="st-key-ai_chat_box"] [data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarUser"]) [data-testid="stChatMessageContent"] {
        background: var(--accent); color: #FFFFFF; border-radius: 18px 18px 4px 18px; margin: 0 0 0 auto !important;
    }
    div[class*="st-key-ai_chat_box"] [data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarUser"]) [data-testid="stChatMessageContent"] * { color: #FFFFFF !important; }
    div[class*="st-key-ai_chat_box"] [data-testid="stChatMessageContent"] h1,
    div[class*="st-key-ai_chat_box"] [data-testid="stChatMessageContent"] h2,
    div[class*="st-key-ai_chat_box"] [data-testid="stChatMessageContent"] h3,
    div[class*="st-key-ai_chat_box"] [data-testid="stChatMessageContent"] h4 { font-size: 16px !important; margin: 4px 0 6px 0; padding: 0; }
    div[class*="st-key-ai_chat_box"] [data-testid="stChatMessageContent"] p { margin-bottom: 4px; }
    div[data-testid="stChatInput"] { border-radius: 16px !important; }
    div[data-testid="stChatInput"] textarea { background: var(--muted) !important; }
    </style>
    """, unsafe_allow_html=True)


inject_design_system()


def _render_signup_confirm_body():
    pending = st.session_state.get('pending_signup')
    if not pending:
        return

    st.markdown("입력하신 회원가입 정보가 맞는지 다시 한번 확인해 주세요.")
    st.write("")
    st.markdown(f"""
        <div class='confirm-row'><span class='k'>부서명</span><span class='v'>{pending['dept']}</span></div>
        <div class='confirm-row'><span class='k'>담당자명</span><span class='v'>{pending['manager']}</span></div>
        <div class='confirm-row'><span class='k'>아이디</span><span class='v'>{pending['id']}</span></div>
    """, unsafe_allow_html=True)
    st.write("")

    c1, c2 = st.columns(2)
    with c1:
        btn_cancel = st.button("다시 입력하기", key="signup_confirm_cancel", width="stretch")
    with c2:
        btn_done = st.button("완료", key="signup_confirm_done", width="stretch", type="primary")

    if btn_cancel:
        st.session_state['pending_signup'] = None
        st.session_state['show_signup_confirm'] = False
        st.rerun()

    if btn_done:
        with st.spinner("계정을 생성하고 있어요. 조금만 기다려주세요."):
            ok = finalize_signup(pending)
        st.session_state['pending_signup'] = None
        st.session_state['show_signup_confirm'] = False
        if ok:
            st.session_state['signup_success_msg'] = f"[{pending['id']}] 계정이 생성되었습니다. 바로 로그인하실 수 있습니다."
        st.rerun()


if hasattr(st, "dialog"):
    @st.dialog("회원가입 정보 확인")
    def show_signup_confirm_dialog():
        _render_signup_confirm_body()
elif hasattr(st, "experimental_dialog"):
    @st.experimental_dialog("회원가입 정보 확인")
    def show_signup_confirm_dialog():
        _render_signup_confirm_body()
else:
    def show_signup_confirm_dialog():
        st.markdown("---")
        with st.container(border=True):
            st.markdown("#### 회원가입 정보 확인")
            _render_signup_confirm_body()


def _render_abnormal_access_body():
    st.markdown("현황조사가 정상적으로 제출되지 않은 비정상적인 접근입니다.<br>모든 항목에 대해 내용 입력 후 제출 버튼을 눌러주시기 바랍니다.", unsafe_allow_html=True)
    st.write("")
    if st.button("닫기", width="stretch"):
        st.session_state['show_abnormal_popup'] = False
        st.rerun()

if hasattr(st, "dialog"):
    @st.dialog("접근 안내")
    def show_abnormal_access_dialog():
        _render_abnormal_access_body()
elif hasattr(st, "experimental_dialog"):
    @st.experimental_dialog("접근 안내")
    def show_abnormal_access_dialog():
        _render_abnormal_access_body()
else:
    def show_abnormal_access_dialog():
        st.markdown("---")
        with st.container(border=True):
            st.markdown("#### 접근 안내")
            _render_abnormal_access_body()


def _render_preview_body(filename, file_url, legacy_data):
    import re
    file_ext = filename.split('.')[-1].lower() if filename else ''
    content = None
    
    if legacy_data and len(legacy_data) > 0:
        content = legacy_data
    elif file_url and str(file_url).startswith("http"):
        with st.spinner("파일을 실시간으로 불러오는 중입니다..."):
            try:
                session = requests.Session()
                r = session.get(file_url, timeout=15)
                
                if "Virus scan warning" in r.text or 'id="download-form"' in r.text:
                    action_match = re.search(r'id="download-form"\s+action="([^"]+)"', r.text)
                    id_match = re.search(r'name="id"\s+value="([^"]+)"', r.text)
                    confirm_match = re.search(r'name="confirm"\s+value="([^"]+)"', r.text)
                    uuid_match = re.search(r'name="uuid"\s+value="([^"]+)"', r.text)
                    
                    if action_match and id_match and confirm_match:
                        download_url = action_match.group(1)
                        if not download_url.startswith("http"):
                            download_url = "https://drive.google.com" + download_url
                            
                        params = {
                            "id": id_match.group(1),
                            "export": "download",
                            "confirm": confirm_match.group(1)
                        }
                        if uuid_match:
                            params["uuid"] = uuid_match.group(1)
                            
                        r = session.get(download_url, params=params, cookies=r.cookies, timeout=15)
                    else:
                        r = session.get(file_url + "&confirm=t", cookies=r.cookies, timeout=15)

                if r.status_code == 200:
                    content = r.content
                else:
                    st.error(f"파일에 접근할 수 없습니다. (상태 코드: {r.status_code})")
                    return
            except Exception as e:
                st.error(f"통신 에러가 발생했습니다: {e}")
                return
    
    if not content:
        st.error("파일 데이터를 가져오지 못했습니다.")
        return

    if file_ext in ['html', 'htm']:
        st.caption("웹 페이지(HTML) 렌더링 화면입니다.")
        try:
            html_str = content.decode('utf-8')
            components.html(html_str, height=550, scrolling=True)
        except Exception:
            st.error("HTML 파일을 읽을 수 없는 인코딩입니다.")
    else:
        lang = 'python' if file_ext == 'py' else 'javascript' if file_ext == 'js' else 'css' if file_ext == 'css' else 'json' if file_ext == 'json' else 'text'
        st.caption(f"소스코드 및 텍스트 파일 미리보기입니다. ({lang})")
        try:
            text_str = content.decode('utf-8')
            st.code(text_str, language=lang)
        except Exception:
            st.error("텍스트로 변환할 수 없는 파일 형식이거나 인코딩 오류입니다.")

if hasattr(st, "dialog"):
    @st.dialog("산출물 미리보기", width="large")
    def show_preview_modal(filename, file_url, legacy_data):
        _render_preview_body(filename, file_url, legacy_data)
elif hasattr(st, "experimental_dialog"):
    @st.experimental_dialog("산출물 미리보기", width="large")
    def show_preview_modal(filename, file_url, legacy_data):
        _render_preview_body(filename, file_url, legacy_data)
else:
    def show_preview_modal(filename, file_url, legacy_data):
        st.warning("현재 Streamlit 버전에서는 모달 팝업을 지원하지 않습니다. 버전을 업데이트해 주세요.")


def show_login_page():
    col1, col2, col3 = st.columns(3)
    with col2:
        with st.container(border=True):
            st.markdown("<div class='login-hero-inner'>", unsafe_allow_html=True)

            _, logo_col, _ = st.columns(3)
            with logo_col:
                safe_show_logo(width=200)

            st.markdown("""
                <div style='text-align:center; margin-top:14px;'>
                    <h2 style='text-align: center; margin-top: 4px;'>
                        AI 교육혁신처 실험실 <span class='gradient-text'>포털</span>
                    </h2>
                    <p style='text-align:center; color:var(--muted-foreground); font-size:14px; margin-top:-6px;'>  
                    </p>
                </div>
            """, unsafe_allow_html=True)
            st.write("<br>", unsafe_allow_html=True)

            tab_login, tab_signup = st.tabs(["로그인", "회원가입"])

            with tab_login:
                with st.form("login_form"):
                    user_id = st.text_input("ID 또는 이메일", key="login_id", placeholder="예: hongildong")
                    password = st.text_input("패스워드", type="password", key="login_pw", placeholder="비밀번호를 입력하세요")
                    st.write("<br>", unsafe_allow_html=True)
                    login_submit = st.form_submit_button("로그인", width="stretch")

                if login_submit:
                    users_db = st.session_state['app_data']['users_db']
                    user_info = users_db.get(user_id)
                    if user_info is None or user_info.get("password") != password:
                        st.error("아이디가 존재하지 않거나 비밀번호가 틀렸습니다.")
                    elif not user_info.get("approved", True):
                        st.warning("아직 관리자 승인이 완료되지 않은 계정입니다. 관리자에게 문의해 주세요.")
                    else:
                        st.session_state['logged_in'] = True
                        st.session_state['user_id'] = user_id
                        st.session_state['last_activity'] = now_kst()
                        st.query_params["uid"] = user_id
                        st.rerun()

            with tab_signup:
                if st.session_state.get('signup_success_msg'):
                    st.success(st.session_state['signup_success_msg'])
                    st.session_state['signup_success_msg'] = None

                with st.form("signup_form"):
                    new_dept = st.text_input("부서명", key="signup_dept", placeholder="예: 교육혁신처")
                    new_manager = st.text_input("담당자명", key="signup_manager", placeholder="예: 홍길동")
                    new_id = st.text_input("새 ID", key="signup_id", placeholder="예: hongildong01")
                    new_pw = st.text_input("새 패스워드", type="password", key="signup_pw", placeholder="영문/숫자 조합 8자 이상 권장")
                    new_pw_check = st.text_input("패스워드 확인", type="password", key="signup_pw_chk", placeholder="비밀번호를 한번 더 입력하세요")
                    signup_submit = st.form_submit_button("계정 생성하기", width="stretch")

                if signup_submit:
                    users_db = st.session_state['app_data']['users_db']
                    if not new_dept.strip() or not new_manager.strip() or not new_id.strip() or not new_pw.strip():
                        st.error("부서명, 담당자명, 아이디, 비밀번호는 모두 필수 입력 항목입니다.")
                    elif new_id in users_db:
                        st.error("이미 사용 중인 아이디입니다.")
                    elif new_pw != new_pw_check:
                        st.error("비밀번호가 일치하지 않습니다.")
                    else:
                        st.session_state['pending_signup'] = {
                            "dept": new_dept.strip(),
                            "manager": new_manager.strip(),
                            "id": new_id.strip(),
                            "pw": new_pw
                        }
                        st.session_state['show_signup_confirm'] = True
                        st.rerun()

    if st.session_state.get('show_signup_confirm') and st.session_state.get('pending_signup'):
        show_signup_confirm_dialog()


def _render_survey_success_body():
    st.markdown("제출이 정상적으로 완료되었습니다.<br><br>보내주신 내용을 꼼꼼히 검토하여 개선 업무를 선정한 뒤, 담당자 1:1 미팅 일정을 잔디 메시지로 개별 안내해 드릴 예정입니다.", unsafe_allow_html=True)
    st.write("")
    if st.button("확인하였습니다.", width="stretch", type="primary"):
        st.session_state['show_survey_success'] = False
        st.rerun()

if hasattr(st, "dialog"):
    @st.dialog("제출 완료 안내")
    def show_survey_success_dialog():
        _render_survey_success_body()
elif hasattr(st, "experimental_dialog"):
    @st.experimental_dialog("제출 완료 안내")
    def show_survey_success_dialog():
        _render_survey_success_body()
else:
    def show_survey_success_dialog():
        st.markdown("---")
        with st.container(border=True):
            st.markdown("#### 제출 완료 안내")
            _render_survey_success_body()

def show_survey_page():
    user_id = st.session_state['user_id']
    users_db = st.session_state['app_data'].get('users_db', {})
    uinfo = users_db.get(user_id, {})

    st.markdown("### 부서별 자동화 대상 업무 현황조사")
    st.markdown("""
    <div style='background-color: #FFF3CD; padding: 15px; border-radius: 8px; border: 1px solid #FFEEBA; margin-bottom: 20px; color: #856404;'>
        <b>단순반복성 업무나 자동화가 필요한 업무를 중심으로 작성해 주시기 바랍니다.</b><br>
        ※ 작성 관련 문의: 원격교육지원센터 임현기(내선5203, 또는 1:1 잔디)
    </div>
    """, unsafe_allow_html=True)
    
    with st.form("survey_form"):
        c1, c2 = st.columns(2)
        with c1:
            dept = st.text_input("부서명", value=uinfo.get('dept', ''))
        with c2:
            manager = st.text_input("담당자 성명", value=uinfo.get('manager', ''))

        task_name = st.text_input("업무명", placeholder="예: 멀티스튜디오 예약관리")
        media = st.text_input("관리 매체 (통합정보시스템, 별도 엑셀관리 등)", placeholder="예: 별도 엑셀대장 관리")

        c3, c4 = st.columns(2)
        with c3:
            main_user = st.text_input("주 사용자", placeholder="예: 원격교육지원센터 담당직원, 각 학과 직원")
        with c4:
            freq = st.text_input("업무주기 (주당)", placeholder="예: 주 3회 이상")

        c5, c6 = st.columns(2)
        with c5:
            time_spent = st.text_input("1회 소요시간", placeholder="예: 30분")
        with c6:
            linked_dept = st.text_input("연계 부서", placeholder="예: 각 학과")

        improvement = st.text_area("개선 필요사항", placeholder="- 엑셀에 입력하는 과정에서 오타 발생\n- 수기입력에 행정력 소모 심함\n- 기존 이용내역에 대한 통계 등 누적자료에 대한 분석 어려움")

        submitted = st.form_submit_button("현황조사 제출 완료하기", width="stretch", type="primary")

        if submitted:
            empty_fields = []
            if not dept.strip(): empty_fields.append("부서명")
            if not manager.strip(): empty_fields.append("담당자 성명")
            if not task_name.strip(): empty_fields.append("업무명")
            if not media.strip(): empty_fields.append("관리 매체")
            if not main_user.strip(): empty_fields.append("주 사용자")
            if not freq.strip(): empty_fields.append("업무주기")
            if not time_spent.strip(): empty_fields.append("1회 소요시간")
            if not linked_dept.strip(): empty_fields.append("연계 부서")
            if not improvement.strip(): empty_fields.append("개선 필요사항")

            if empty_fields:
                st.error(f"필수 항목이 누락되었습니다. 제출을 위해 아래의 미입력 항목을 작성해 주세요:\n\n**{', '.join(empty_fields)}**")
            else:
                with st.spinner("입력하신 현황 조사 양식을 제출하고 있어요. 조금만 기다려주세요."):
                    survey_data = {
                        "부서명": dept,
                        "담당자 성명": manager,
                        "업무명": task_name,
                        "관리 매체": media,
                        "주 사용자": main_user,
                        "업무주기": freq,
                        "1회 소요시간": time_spent,
                        "연계 부서": linked_dept,
                        "개선 필요사항": improvement,
                        "제출일": now_kst().strftime("%Y-%m-%d %H:%M:%S"),
                        "User_ID": user_id
                    }
                    st.session_state['app_data'].setdefault('survey', []).append(survey_data)
                    st.session_state['app_data']['users_db'][user_id]['survey_completed'] = True

                    save_data(st.session_state['app_data'])
                if st.session_state.get('last_save_status') != "fail":
                    st.session_state['show_survey_success'] = True
                    st.rerun()

    if st.session_state.get('show_survey_success', False):
        show_survey_success_dialog()
        
    st.write("<br><br>", unsafe_allow_html=True)
    
    _, bottom_logo_col, _ = st.columns(3)
    with bottom_logo_col:
        safe_show_logo(width="stretch")


def get_filtered_repo():
    repo_data = st.session_state['app_data']['repository']
    cat_filter = st.session_state.get(_cat_key, '전체')
    keyword = st.session_state.get(_kw_key, '').strip().lower()
    sort_option = st.session_state.get(_sort_key, '최근 활동순')

    filtered = list(repo_data)

    if cat_filter and cat_filter != "전체":
        filtered = [p for p in filtered if p.get('category', '') == cat_filter]

    if keyword:
        filtered = [
            p for p in filtered
            if keyword in p.get('title', '').lower() or keyword in p.get('desc', '').lower()
        ]

    if sort_option == "최근 활동순":
        filtered = sorted(filtered, key=lambda p: p.get('date', ''), reverse=True)
    elif sort_option == "이슈 많은순":
        filtered = sorted(filtered, key=lambda p: len(p.get('issues', [])), reverse=True)

    return filtered


def render_pagination(total_items, page_state_key, key_prefix):
    total_pages = max(1, math.ceil(total_items / PAGE_SIZE))
    current_page = st.session_state.get(page_state_key, 1)
    if current_page > total_pages:
        current_page = total_pages
        st.session_state[page_state_key] = current_page

    p1, p2, p3, p4, p5 = st.columns(5)
    with p1:
        if st.button("« 처음", key=f"{key_prefix}_first", width="stretch", disabled=(current_page <= 1)):
            st.session_state[page_state_key] = 1
            st.rerun()
    with p2:
        if st.button("‹ 이전", key=f"{key_prefix}_prev", width="stretch", disabled=(current_page <= 1)):
            st.session_state[page_state_key] = current_page - 1
            st.rerun()
    with p3:
        st.markdown(f"<div style='text-align:center; padding-top:8px; font-size:13px; color:var(--muted-foreground);'>{current_page} / {total_pages} 페이지 (총 {total_items}건)</div>", unsafe_allow_html=True)
    with p4:
        if st.button("다음 ›", key=f"{key_prefix}_next", width="stretch", disabled=(current_page >= total_pages)):
            st.session_state[page_state_key] = current_page + 1
            st.rerun()
    with p5:
        if st.button("마지막 »", key=f"{key_prefix}_last", width="stretch", disabled=(current_page >= total_pages)):
            st.session_state[page_state_key] = total_pages
            st.rerun()

    return current_page


def render_board_table(page_items, start_idx):
    table_rows = ""
    for idx, item in enumerate(page_items):
        row_no = start_idx + idx + 1
        issue_cnt = len(item.get('issues', []))
        is_done = bool(item.get('completed_at'))
        status_html = "<span class='proj-status-done'>완료</span>" if is_done else "<span class='proj-status-progress'>진행중</span>"
        manager_name = get_display_name(item['author'])
        table_rows += (
            "<tr>"
            f"<td style='width:40px; color:var(--muted-foreground); font-family:var(--font-mono);'>{row_no}</td>"
            f"<td><span class='board-dept-badge'>{item.get('category', '일반')}</span></td>"
            f"<td style='font-weight:600;'>{item['title']}</td>"
            f"<td style='color:var(--muted-foreground);'>{manager_name}</td>"
            f"<td style='color:var(--muted-foreground); font-size:13px; font-variant-numeric:tabular-nums; white-space:nowrap;'>{item['date']}</td>"
            f"<td style='text-align:center;'>{status_html}</td>"
            f"<td style='text-align:center;'>{issue_cnt}</td>"
            "</tr>"
        )
    board_html = (
        "<table class='board-table'>"
        "<thead><tr>"
        "<th>#</th><th>부서</th><th>프로젝트명</th><th>담당자</th><th>등록일</th>"
        "<th style='text-align:center;'>상태</th>"
        "<th style='text-align:center;'>이슈</th>"
        "</tr></thead>"
        f"<tbody>{table_rows}</tbody>"
        "</table>"
    )
    with st.container(border=True):
        st.markdown("<div class='board-wrapper-marker'></div>", unsafe_allow_html=True)
        st.markdown(board_html, unsafe_allow_html=True)


def render_department_timeline():
    repo_data_all = st.session_state['app_data']['repository']
    if not repo_data_all:
        st.info("타임라인을 표시할 산출물이 없습니다.")
        return

    rows = []
    for item in repo_data_all:
        try:
            start_dt = datetime.strptime(item['date'], "%Y-%m-%d %H:%M")
        except Exception:
            continue

        if item.get('completed_at'):
            try:
                end_dt = datetime.strptime(item['completed_at'], "%Y-%m-%d %H:%M")
                status = "완료"
            except Exception:
                end_dt = now_kst().replace(tzinfo=None)
                status = "진행중"
        else:
            end_dt = now_kst().replace(tzinfo=None)
            status = "진행중"

        if end_dt <= start_dt:
            end_dt = start_dt + timedelta(hours=1)

        rows.append({
            "부서": item.get('category', '일반'),
            "프로젝트명": item['title'],
            "시작": start_dt,
            "종료": end_dt,
            "상태": status,
            "담당자": get_display_name(item.get('author', ''))
        })

    if not rows:
        st.info("타임라인을 계산할 수 있는 유효한 등록일 데이터가 없습니다.")
        return

    timeline_df = pd.DataFrame(rows)
    timeline_df = timeline_df.sort_values("시작")

    # 긴 프로젝트명이 그래프 영역을 잠식하지 않도록 축 라벨은 줄이고, 전체 이름은 마우스를 올리면 보여줍니다.
    _seen = {}
    _labels = []
    for _t in timeline_df["프로젝트명"].astype(str):
        _lab = _t if len(_t) <= 22 else _t[:21] + "…"
        _seen[_lab] = _seen.get(_lab, 0) + 1
        _labels.append(_lab if _seen[_lab] == 1 else f"{_lab} ({_seen[_lab]})")
    timeline_df["표시명"] = _labels

    fig = px.timeline(
        timeline_df, x_start="시작", x_end="종료", y="표시명",
        color="상태",
        color_discrete_map={"완료": "#3182F6", "진행중": "#A8CBFB"},
        hover_data={
            "부서": True, 
            "담당자": True, 
            "상태": True, 
            "프로젝트명": True,
            "표시명": False,
            "시작": "|%Y년 %m월 %d일 %H:%M",
            "종료": "|%Y년 %m월 %d일 %H:%M"
        }
    )
    fig.update_yaxes(autorange="reversed", title="", categoryorder="array", categoryarray=timeline_df["표시명"].tolist())
    fig.update_xaxes(title="", tickformat="%Y.%m.%d", tickangle=0, nticks=7, showgrid=True, gridcolor="#E5E8EB", ticks="outside", tickcolor="#D1D6DB")
    
    fig.update_traces(marker_line_width=0, opacity=0.95)
    fig.update_layout(
        height=max(260, 46 * len(timeline_df) + 40),
        margin=dict(l=10, r=10, t=10, b=30),
        font=dict(family="Pretendard, sans-serif", color="#0F172A", size=12),
        plot_bgcolor='rgba(0,0,0,0)', paper_bgcolor='rgba(0,0,0,0)',
        legend_title_text='상태',
        bargap=0.35
    )
    st.plotly_chart(fig, width="stretch")

    done_rows = [r for r in rows if r["상태"] == "완료"]
    if done_rows:
        st.markdown("###### 부서별 평균 제작 소요 시간 (완료된 산출물 기준)")
        dur_df = pd.DataFrame([
            {"부서": r["부서"], "소요시간(시간)": round((r["종료"] - r["시작"]).total_seconds() / 3600, 1)}
            for r in done_rows
        ])
        avg_df = dur_df.groupby("부서", as_index=False)["소요시간(시간)"].mean()
        avg_df["소요시간(시간)"] = avg_df["소요시간(시간)"].round(1)
        st.dataframe(avg_df, width="stretch", hide_index=True)
    else:
        st.caption("아직 완료 처리된 산출물이 없어 평균 소요 시간을 계산할 수 있습니다. 실험실 목록에서 산출물을 '완료 처리'해 보세요.")


def render_ai_privacy_notice():
    """외부 AI 전송 전 사용자에게 데이터 처리 범위와 주의사항을 안내합니다."""
    expanded = not bool(st.session_state.get("ai_privacy_ack", False))
    with st.expander("AI 기능 사용 전 개인정보 보호 안내", expanded=expanded):
        st.warning(
            "이 기능은 입력 내용과 파일에서 추출한 분석 결과를 외부 NVIDIA AI API로 전송하여 답변을 생성합니다."
        )
        st.markdown(
            "- 주민등록번호, 연락처, 이메일, 계좌번호, 비밀번호, API 키 등 민감정보는 입력하지 마세요.\n"
            "- 시스템은 일부 개인정보와 인증정보를 자동으로 마스킹한 뒤 전송합니다.\n"
            "- 자동 탐지가 모든 민감정보를 찾아낸다고 보장할 수 있으므로, 원본 파일을 직접 확인한 후 사용하세요.\n"
            "- 민감정보가 포함된 파일은 먼저 비식별화하거나 외부 AI 사용을 중단하세요."
        )
        st.caption("일반적인 기획, 구조, 오류 분석에는 사용할 수 있지만 기밀 원문 전송은 권장하지 않습니다.")
        st.checkbox(
            "위 안내를 읽었으며, 외부 AI 전송 범위를 이해했습니다.",
            key="ai_privacy_ack"
        )
    return bool(st.session_state.get("ai_privacy_ack", False))

@st.dialog("AI 어시스턴트", width="large")
def show_ai_assistant_dialog(ai_privacy_ack):
    st.markdown(
        "<div class='ai-intro'><div class='ai-intro-title'>궁금한 걸 편하게 물어보세요</div>"
        "<div class='ai-intro-sub'>파일을 올리면 형식과 내용을 확인한 근거로 답해요.</div></div>",
        unsafe_allow_html=True
    )
    if ai_privacy_ack:
        st.markdown("<span class='ai-chip-ok'>개인정보 안내 확인 완료 · 민감정보는 자동으로 가려서 보내요</span>", unsafe_allow_html=True)
    else:
        st.warning("먼저 개인정보 보호 안내를 확인해 주세요.")

    with st.expander("파일 첨부 (선택)", expanded=bool(st.session_state.get("floating_chat_file"))):
        chat_file = st.file_uploader(
            "분석할 파일",
            accept_multiple_files=False,
            key="floating_chat_file",
            label_visibility="collapsed",
            help="CSV, Excel, JSON, TXT, PDF, Word, PowerPoint, 이미지 등. 읽지 못한 내용은 추측하지 않아요."
        )
        if chat_file:
            st.caption(f"첨부됨: {chat_file.name} · {len(chat_file.getvalue()):,} bytes")

    chat_box = st.container(height=400, key="ai_chat_box")
    with chat_box:
        for msg in st.session_state['ai_chat_history']:
            with st.chat_message(msg["role"]):
                st.markdown(_no_mermaid(msg.get("display", msg["content"])))

    quick_prompt = None
    if len(st.session_state['ai_chat_history']) <= 1:
        _qs = ["산출물 설명 정리해 줘", "오류 원인 같이 찾아 줘", "업무 자동화 아이디어 알려 줘"]
        _qcols = st.columns(len(_qs), gap="small")
        for _qc, _q in zip(_qcols, _qs):
            with _qc:
                if st.button(_q, key=f"ai_quick_{_q}", width="stretch", disabled=not ai_privacy_ack):
                    quick_prompt = _q

    chat_input_col, new_question_col = st.columns([8.8, 1.2], gap="small")
    with chat_input_col:
        chat_prompt = st.chat_input(
            "질문을 입력해 주세요",
            key="floating_chat_input",
            disabled=not ai_privacy_ack
        )
    with new_question_col:
        st.markdown("<div style='height:8px;'></div>", unsafe_allow_html=True)
        new_question_clicked = st.button(
            "새 질문",
            key="new_ai_question_bottom",
            width="stretch",
            disabled=not ai_privacy_ack
        )

    if new_question_clicked:
        st.session_state['ai_chat_history'] = [
            {"role": "assistant", "content": "안녕하세요. AI 어시스턴트예요. 대학 행정 자동화나 개발 관련 궁금증을 편하게 물어보세요."}
        ]
        st.session_state.pop("floating_chat_file", None)
        st.rerun(scope="fragment")

    if quick_prompt and not chat_prompt:
        chat_prompt = quick_prompt

    if chat_prompt:
        question = chat_prompt.strip()
        evidence = ""
        attachment_label = ""
        if chat_file:
            attachment_label = f"첨부파일: `{chat_file.name}`"
            evidence = analyze_file_bytes(chat_file.getvalue(), chat_file.name, chat_file.type)
        elif not question:
            question = "첨부 파일을 분석해 주세요."

        safe_question, question_findings = sanitize_sensitive_text(question)
        safe_evidence, evidence_findings = sanitize_sensitive_text(evidence)
        detected_findings = sorted(set(question_findings + evidence_findings))
        if detected_findings:
            st.warning("민감정보가 감지되어 외부 AI 전송 전에 자동 마스킹했습니다: " + ", ".join(detected_findings))

        display_user = question + (f"\n\n{attachment_label}" if attachment_label else "")
        payload_user = safe_question
        if safe_evidence:
            payload_user += f"\n\n[첨부파일의 확인된 분석 결과]\n{safe_evidence}"
        elif chat_file:
            payload_user += "\n\n[첨부파일 분석 결과]\n파일을 읽지 못했습니다. 확인되지 않은 내용은 추측하지 마세요."

        st.session_state['ai_chat_history'].append({
            "role": "user",
            "content": payload_user,
            "display": display_user,
            "payload": payload_user
        })

        with chat_box:
            with st.chat_message("user"):
                st.markdown(display_user)

            with st.chat_message("assistant"):
                messages = [{
                    "role": "system",
                    "content": _build_ai_guardrail_system("당신은 대학 행정 자동화 및 개발을 돕는 친절한 AI 어시스턴트입니다.")
                }]
                recent_history = st.session_state['ai_chat_history'][-AI_CHAT_HISTORY_LIMIT:]
                for m in recent_history:
                    if m["role"] in ["user", "assistant"]:
                        messages.append({
                            "role": m["role"],
                            "content": _clip_text(m.get("payload", m["content"]), AI_CHAT_MESSAGE_LIMIT)
                        })
                bot_ans = st.write_stream(stream_nvidia_llm_messages(messages))

        st.session_state['ai_chat_history'].append({"role": "assistant", "content": bot_ans, "payload": bot_ans})
        st.rerun(scope="fragment")

# ==========================================
# 5. 메인 대시보드 화면
# ==========================================
def show_main_page():

    current_user_id = st.session_state.get('user_id', '')
    users_db = st.session_state['app_data'].get('users_db', {})
    uinfo = users_db.get(current_user_id, {})
    
    if not uinfo.get('survey_completed', False):
        st.session_state['show_abnormal_popup'] = True
        st.rerun()

    now = now_kst()
    if 'last_activity' in st.session_state and now > st.session_state['last_activity'] + timedelta(minutes=AUTO_LOGOUT_MINUTES):
        keys_to_clear = ['logged_in', 'user_id', 'last_activity', 'show_survey_success', 'pending_signup']
        for k in keys_to_clear:
            if k in st.session_state:
                del st.session_state[k]
        st.session_state['logged_in'] = False
        if "uid" in st.query_params:
            del st.query_params["uid"]
        st.rerun()

    col_title, col_ui = st.columns([5, 5])
    display_name = get_display_name(current_user_id)

    with col_title:
        st.markdown(f"### AI 교육혁신처 실험실 포털(GitHub) <span class='gradient-text'>프로젝트 현황</span>", unsafe_allow_html=True)
        st.caption(f"환영합니다, **{display_name}**님")

    with col_ui:
        r1, r2, r3, r4 = st.columns(4)
        with r1:
            if st.button("로그아웃", width="stretch"):
                keys_to_clear = ['logged_in', 'user_id', 'last_activity', 'show_survey_success', 'pending_signup']
                for k in keys_to_clear:
                    if k in st.session_state:
                        del st.session_state[k]
                st.session_state['logged_in'] = False
                if "uid" in st.query_params:
                    del st.query_params["uid"]
                st.rerun()
        with r2:
            st.markdown(f"<div id='realtime-timer-badge'><span id='realtime-timer'>--:--</span></div>", unsafe_allow_html=True)
            inject_timer_js()
        with r3:
            if st.button("연장", width="stretch"):
                st.session_state['last_activity'] = now_kst()
                st.rerun()
        with r4:
            st.markdown(f"<div style='text-align:right; font-size:12px; color:var(--muted-foreground); padding-top:10px; font-family:var(--font-mono);'>기준일자: {now_kst().strftime('%Y. %m. %d. %H:%M')}</div>", unsafe_allow_html=True)

    repo_data_all = st.session_state['app_data']['repository']
    total_projects = len(repo_data_all)
    unique_authors = len(set([p['author'] for p in repo_data_all])) if repo_data_all else 0

    all_issues = []
    for p in repo_data_all:
        all_issues.extend(p.get('issues', []))
    total_issues = len(all_issues)
    open_issues = len([i for i in all_issues if i.get('status') == '진행중'])
    done_issues = len([i for i in all_issues if i.get('status') == '완료'])

    total_feedbacks = sum(len(p.get('feedbacks', [])) for p in repo_data_all)
    is_admin = is_user_admin(current_user_id)
    
    menu_tabs = ["대시보드 현황", "실험실", "계정 관리", "현황 조사 제출 관리"] if is_admin else ["대시보드 현황", "실험실"]
    
    st.markdown("""
        <style>
        div[data-testid="stRadio"] {
            width: 100% !important;
            background: transparent !important;
        }
        div[data-testid="stRadio"] > div[role="radiogroup"] {
            background-color: transparent !important;
            border: none !important;
            display: flex !important;
            flex-direction: row !important;
            flex-wrap: nowrap !important;
            gap: 28px !important; 
            padding: 0 !important;
            margin-bottom: 24px !important;
        }
        div[data-testid="stRadio"] div[role="radio"] > div:first-child,
        div[data-testid="stRadio"] label[data-baseweb="radio"] > div:first-child,
        div[data-testid="stRadio"] label > div:first-child {
            display: none !important;
        }
        div[data-testid="stRadio"] input[type="radio"] {
            display: none !important;
        }
        div[data-testid="stRadio"] label[data-testid="stRadioOption"] > div > div:first-child {
            display: none !important;
        }
        div[data-testid="stRadio"] label {
            cursor: pointer !important;
            padding: 0 !important;
            margin: 0 !important;
            background: transparent !important;
            align-items: center !important;
            gap: 0 !important;
        }
        div[data-testid="stRadio"] label p {
            font-size: 16px !important;
            font-weight: 600 !important;
            color: #8B95A1 !important; 
            margin: 0 !important;
            padding: 4px 4px 8px 4px !important; 
            border-bottom: 3px solid transparent !important; 
            white-space: nowrap !important;
            transition: color 0.2s ease !important;
        }
        div[data-testid="stRadio"] label:hover p {
            color: #3182F6 !important;
        }
        div[data-testid="stRadio"] label[data-checked="true"] p,
        div[data-testid="stRadio"] label[aria-checked="true"] p,
        div[data-testid="stRadio"] label:has(input:checked) p {
            color: #3182F6 !important; 
            font-weight: 700 !important;
            border-bottom: 3px solid #3182F6 !important; 
        }
        </style>
    """, unsafe_allow_html=True)
    
    if 'active_tab' not in st.session_state:
        st.session_state['active_tab'] = "대시보드 현황"
        
    selected_tab = st.radio("메뉴 이동", menu_tabs, horizontal=True, label_visibility="collapsed", key="active_tab")

    # ---------------- 탭 1: 대시보드 현황 ----------------
    if selected_tab == "대시보드 현황":
        m1, m2, m3, m4 = st.columns(4)
        with m1:
            st.markdown(f"<div class='metric-card'><div class='label'>전체 프로젝트</div><div class='value'>{total_projects}</div><div class='sub'>공개(Public) 프로젝트 기준</div></div>", unsafe_allow_html=True)
        with m2:
            st.markdown(f"<div class='metric-card'><div class='label'>월간 프로젝트</div><div class='value'>{total_projects}</div><div class='sub'>최근 30일 활동</div></div>", unsafe_allow_html=True)
        with m3:
            st.markdown(f"<div class='metric-card'><div class='label'>전체 이슈</div><div class='value'>{total_issues}</div><div class='sub'>진행중 {open_issues} / 완료 {done_issues}</div></div>", unsafe_allow_html=True)
        with m4:
            st.markdown(f"<div class='metric-card'><div class='label'>프로젝트 담당자</div><div class='value'>{unique_authors}</div><div class='sub'>참여 개발자 수</div></div>", unsafe_allow_html=True)

        st.write("<br>", unsafe_allow_html=True)
        chart_col1, chart_col2 = st.columns(2)
        with chart_col1:
            with st.container(border=True, height=380):
                st.markdown("##### 프로젝트 활동 현황")
                st.caption("최근 7일간 실제 등록된 산출물 건수")
                if repo_data_all:
                    today = now_kst().replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
                    date_range = [today - timedelta(days=i) for i in range(6, -1, -1)]

                    parsed_dates = []
                    for p in repo_data_all:
                        try:
                            d = datetime.strptime(p.get('date', ''), "%Y-%m-%d %H:%M")
                            parsed_dates.append(d.date())
                        except Exception:
                            continue

                    counts = []
                    for d in date_range:
                        counts.append(parsed_dates.count(d.date()))

                    trend_df = pd.DataFrame({
                        "일자": [d.strftime("%Y-%m-%d") for d in date_range],
                        "등록 건수": counts
                    })
                    trend_df["일자"] = pd.to_datetime(trend_df["일자"])

                    fig = px.bar(trend_df, x="일자", y="등록 건수", title="", labels={'일자': '', '등록 건수': ''})
                    fig.update_traces(marker_color='#3182F6', marker_line_width=0)
                    fig.update_xaxes(tickformat="%m-%d")
                    fig.update_layout(
                        height=260, margin=dict(l=20, r=20, t=10, b=20),
                        font=dict(family="Pretendard, sans-serif", color="#0F172A"),
                        plot_bgcolor='rgba(0,0,0,0)', paper_bgcolor='rgba(0,0,0,0)'
                    )
                    st.plotly_chart(fig, width="stretch")
                else:
                    st.info("시각화할 프로젝트 데이터가 부족합니다.")
        with chart_col2:
            with st.container(border=True, height=380):
                st.markdown("##### 부서별 프로젝트 분포")
                st.caption("부서별 등록 산출물 비중")
                if repo_data_all:
                    df_repo = pd.DataFrame(repo_data_all)
                    cat_counts = df_repo.get('category', pd.Series(['미분류'] * len(df_repo))).value_counts().reset_index()
                    cat_counts.columns = ['부서', '건수']
                    fig_pie = px.pie(
                        cat_counts, values='건수', names='부서', hole=0.65,
                        color_discrete_sequence=['#3182F6', '#4D7CFF', '#7fa4ff', '#a9c1ff', '#0F172A', '#64748B', '#CBD5E1']
                    )
                    fig_pie.update_layout(
                        height=260, margin=dict(l=10, r=10, t=10, b=10), showlegend=True,
                        font=dict(family="Pretendard, sans-serif", color="#0F172A"),
                        paper_bgcolor='rgba(0,0,0,0)'
                    )
                    st.plotly_chart(fig_pie, width="stretch")
                else:
                    st.info("등록된 프로젝트가 없어 부서 분포를 표시할 수 없습니다.")

        st.write("<br>", unsafe_allow_html=True)
        st.markdown("##### 부서별 제작 타임라인")
        st.caption("등록일부터 완료 처리일까지의 제작 소요 기간을 보여줍니다. (실험실에서 삭제된 산출물은 집계에서 제외됩니다)")
        with st.container(border=True):
            render_department_timeline()

        st.write("<br>", unsafe_allow_html=True)
        st.markdown("##### 최근 활동 프로젝트")
        st.caption("좌측 사이드바의 부서/검색어 필터가 이 목록에도 동일하게 적용됩니다.")

        dashboard_filtered = get_filtered_repo()

        if not dashboard_filtered:
            if repo_data_all:
                st.info("사이드바 필터/검색어 조건에 맞는 산출물이 없습니다. 사이드바에서 필터를 초기화해 보세요.")
            else:
                st.info("등록된 산출물 프로젝트가 없습니다. [실험실] 탭에서 등록해 주세요.")
        else:
            current_dash_page = render_pagination(len(dashboard_filtered), 'dashboard_page', 'dash_bottom')
            start_idx = (current_dash_page - 1) * PAGE_SIZE
            end_idx = start_idx + PAGE_SIZE
            page_items = dashboard_filtered[start_idx:end_idx]

            render_board_table(page_items, start_idx)

    # ---------------- 탭 2: 산출물 커뮤니티 및 저장소 (실험실) ----------------
    elif selected_tab == "실험실":
        st.markdown("### 실험실")
        st.caption("대학 구성원들이 공유한 개발 산출물을 탐색하고, 피드백과 이슈로 함께 개선해 나가는 공간입니다.")
        ai_privacy_ack = render_ai_privacy_notice()

        # --- [AI 어시스턴트: 오른쪽 아래 버튼 → 팝업창] ---
        st.markdown("""<style>
        .st-key-open_ai_dialog { position: fixed; right: 28px; bottom: 84px; z-index: 999; width: auto !important; }
        .st-key-open_ai_dialog div[data-testid="stButton"] > button { border-radius: 999px !important; padding: 12px 22px !important; min-height: 48px;
            border: none !important; background-color: var(--accent) !important; box-shadow: var(--shadow-lg); }
        .st-key-open_ai_dialog div[data-testid="stButton"] > button:hover { background-color: var(--accent-strong) !important; }
        .st-key-open_ai_dialog div[data-testid="stButton"] > button p { color: #fff !important; font-weight: 700; }
        </style>""", unsafe_allow_html=True)
        if st.button("AI 어시스턴트", key="open_ai_dialog"):
            show_ai_assistant_dialog(ai_privacy_ack)

        st.write("<br>", unsafe_allow_html=True)

        rm1, rm2, rm3, rm4 = st.columns(4)
        with rm1:
            st.markdown(f"<div class='metric-card'><div class='label'>전체 산출물</div><div class='value'>{total_projects}</div><div class='sub'>커뮤니티 공개 기준</div></div>", unsafe_allow_html=True)
        with rm2:
            st.markdown(f"<div class='metric-card'><div class='label'>참여 담당자</div><div class='value'>{unique_authors}</div><div class='sub'>산출물 공유자 수</div></div>", unsafe_allow_html=True)
        with rm3:
            st.markdown(f"<div class='metric-card'><div class='label'>누적 피드백</div><div class='value'>{total_feedbacks}</div><div class='sub'>커뮤니티 토론 건수</div></div>", unsafe_allow_html=True)
        with rm4:
            st.markdown(f"<div class='metric-card'><div class='label'>전체 이슈</div><div class='value'>{total_issues}</div><div class='sub'>진행중 {open_issues} / 완료 {done_issues}</div></div>", unsafe_allow_html=True)

        st.write("<br>", unsafe_allow_html=True)

        with st.expander("새로운 산출물(결과물) 업로드 하기", expanded=False):
            my_dept = get_user_dept(current_user_id)
            st.info(f"업로드 시 부서는 회원가입 시 등록하신 **[{my_dept}]** 으로 자동 지정됩니다.")
            with st.form("upload_form", clear_on_submit=True):
                proj_name = st.text_input("프로젝트 명", placeholder="예: 학사행정 챗봇 자동응답 시스템")
                proj_desc = st.text_area("산출물 설명", placeholder="예: 학생 문의를 자동으로 분류하고 답변하는 AI 챗봇입니다.")
                uploaded_files = st.file_uploader("산출물 파일 첨부 (여러 개 선택 가능)", accept_multiple_files=True)
                thumb_upload = st.file_uploader("대표 이미지 (갤러리 썸네일, 선택)", type=["png", "jpg", "jpeg", "webp", "gif"], key="upload_thumb")
                st.caption("보안상 업로드된 코드/스크립트 파일을 서버에서 직접 실행하는 기능은 제공하지 않습니다. HTML, 파이썬 파일 등은 새 창에서 미리보기가 가능합니다.")

                if st.form_submit_button("실험실에 배포하기", width="stretch"):
                    if proj_name and uploaded_files:
                        with st.spinner("파일을 안전하게 업로드 중입니다... (여러 파일일 경우 다소 시간이 소요됩니다)"):
                            existing_ids = [item['id'] for item in repo_data_all] if repo_data_all else [0]
                            new_id = max(existing_ids) + 1 if existing_ids else 1
                            auto_dept = get_user_dept(current_user_id)
                            ensure_category_exists(auto_dept)
                            
                            file_list = []
                            for uf in uploaded_files:
                                try:
                                    url = upload_to_gdrive_and_get_link(uf)
                                    file_list.append({"filename": uf.name, "file_url": url, "version": 1,
                                                      "version_note": "최초 등록", "version_date": now_kst().strftime("%Y-%m-%d %H:%M"),
                                                      "version_author": str(st.session_state.get('user_id', ''))})
                                except Exception as e:
                                    st.error(f"'{uf.name}' 업로드 실패: {e}")
                                    
                            if file_list and thumb_upload is not None:
                                try:
                                    t_url = upload_to_gdrive_and_get_link(thumb_upload)
                                    file_list.append({"filename": thumb_upload.name, "file_url": t_url, "is_thumb": True})
                                except Exception as e:
                                    st.error(f"대표 이미지 업로드 실패: {e}")

                            if file_list:
                                new_item = {
                                    "id": new_id,
                                    "title": proj_name,
                                    "category": auto_dept,
                                    "desc": proj_desc,
                                    "author": st.session_state.get('user_id', '익명'),
                                    "date": now_kst().strftime("%Y-%m-%d %H:%M"),
                                    "filename": file_list[0]['filename'] if file_list else "",
                                    "file_url": file_list[0]['file_url'] if file_list else "",
                                    "files": file_list,
                                    "feedbacks": [],
                                    "issues": [],
                                    "completed_at": None
                                }
                                st.session_state['app_data']['repository'].append(new_item)
                                save_data(st.session_state['app_data'])
                                
                                if st.session_state.get('last_save_status') != "fail":
                                    st.success("배포했어요.")
                                    st.rerun()
                    else:
                        st.error("프로젝트 명과 파일을 모두 올려 주세요.")

        st.markdown("---")

        filtered_repo = get_filtered_repo()
        active_filters = []
        if st.session_state.get(_cat_key, '전체') != '전체':
            active_filters.append(f"부서: {st.session_state[_cat_key]}")
        if st.session_state.get(_kw_key, '').strip():
            active_filters.append(f"검색어: '{st.session_state[_kw_key]}'")
        filter_desc = f" ({' / '.join(active_filters)} 적용 중)" if active_filters else ""

        h1, h2 = st.columns(2)
        with h1:
            st.markdown(f"#### 실험실 업로드 목록{filter_desc}")
        with h2:
            st.markdown(f"<div style='text-align:right; padding-top:8px; color:var(--muted-foreground); font-size:13px;'>정렬: {st.session_state.get(_sort_key, '최근 활동순')} · 총 {len(filtered_repo)}건</div>", unsafe_allow_html=True)

        if not filtered_repo:
            if repo_data_all:
                st.info("사이드바 필터/검색어 조건에 맞는 산출물이 없습니다. 사이드바에서 필터를 초기화해 보세요.")
            else:
                st.info("아직 공유된 산출물이 없습니다. 위의 업로드 영역에서 첫 산출물을 공유해 보세요.")
        else:
            view_mode = st.segmented_control("보기 방식", ["갤러리", "목록"], default="갤러리", key="repo_view_mode", label_visibility="collapsed") or "갤러리"
            selected_id = st.session_state.get("gallery_selected_id")
            items_to_show = filtered_repo

            if view_mode == "갤러리":
                selected_item = next((p for p in filtered_repo if str(p['id']) == str(selected_id)), None) if selected_id is not None else None
                if selected_item is None:
                    items_to_show = []
                    g_cols_n = 3
                    gal_limit = st.session_state.get("gal_limit", 12)
                    gal_visible = filtered_repo[:gal_limit]
                    _prefetch_thumbs(gal_visible, 560)
                    for row_start in range(0, len(gal_visible), g_cols_n):
                        g_cols = st.columns(g_cols_n)
                        for g_col, g_item in zip(g_cols, gal_visible[row_start:row_start + g_cols_n]):
                            with g_col:
                                with st.container(border=True, height=410):
                                    _render_thumb_clickable(g_item, "gal")
                                    g_done = bool(g_item.get('completed_at'))
                                    g_status = "<span class='proj-status-done'>완료</span>" if g_done else "<span class='proj-status-progress'>진행중</span>"
                                    st.markdown(
                                        f"<div class='gal-title'>{_html.escape(str(g_item['title']))}</div>"
                                        f"<div class='gal-meta'>{g_status}<span class='repo-cat-badge'>v{_latest_version(g_item)}</span></div>"
                                        f"<div class='gal-sub'>{_html.escape(str(g_item.get('category', '일반')))} · {_html.escape(str(get_display_name(g_item['author'])))} · {_html.escape(str(g_item['date'])[:10])}</div>",
                                        unsafe_allow_html=True
                                    )
                                    if st.button("자세히 보기", key=f"gal_open_{g_item['id']}", width="stretch"):
                                        st.session_state["gallery_selected_id"] = g_item['id']
                                        st.rerun()
                    if len(filtered_repo) > gal_limit:
                        if st.button(f"더 보기 (남은 {len(filtered_repo) - gal_limit}개)", key="gal_more", width="stretch"):
                            st.session_state["gal_limit"] = gal_limit + 12
                            st.rerun()
                else:
                    items_to_show = [selected_item]
                    if st.button("← 갤러리로 돌아가기", key="gal_back"):
                        st.session_state["gallery_selected_id"] = None
                        st.rerun()

            list_limit = st.session_state.get("list_limit", 5)
            if view_mode == "목록":
                items_to_show = filtered_repo[:list_limit]
                _prefetch_thumbs(items_to_show, 560)

            for item in items_to_show:
                with st.container(border=True):
                    st.markdown("<div class='repo-card-inner'>", unsafe_allow_html=True)

                    top_col, action_col = st.columns(2)
                    with top_col:
                        if _get_thumb_entry(item):
                            _render_thumb_clickable(item, "lst")
                        is_done = bool(item.get('completed_at'))
                        status_html = "<span class='proj-status-done'>완료</span>" if is_done else "<span class='proj-status-progress'>진행중</span>"
                        manager_name = get_display_name(item['author'])

                        st.markdown(
                            f"<div class='repo-title-row'>"
                            f"<p class='repo-title'>{_html.escape(str(item['title']))}</p>{status_html}"
                            f"<span class='repo-cat-badge' style='margin-left:6px'>v{_latest_version(item)}</span>"
                            f"</div>",
                            unsafe_allow_html=True
                        )
                        completed_part = f" · 완료 {item['completed_at']}" if is_done else ""
                        st.markdown(f"""
                            <div class='repo-meta-row'>
                                <span class='repo-cat-badge'>{item.get('category', '일반')}</span>
                                <span class='repo-author-badge'>{manager_name} · 등록 {item['date']}{completed_part}</span>
                            </div>
                        """, unsafe_allow_html=True)
                        st.markdown(f"<p class='repo-desc'>{_fmt_text(item['desc'])}</p>", unsafe_allow_html=True)

                    current_user_str = str(st.session_state.get('user_id', '')).strip()
                    if current_user_str.endswith(".0"): 
                        current_user_str = current_user_str[:-2]
                        
                    item_author_str = str(item.get('author', '')).strip()
                    if item_author_str.endswith(".0"): 
                        item_author_str = item_author_str[:-2]
                        
                    can_manage = (current_user_str == item_author_str or is_user_admin(st.session_state.get('user_id')))

                    with action_col:
                        latest_v = _latest_version(item)
                        existing_files = _files_of_version(item, latest_v)
                        if not existing_files:
                            st.markdown("<div style='text-align:center; padding:10px; color:var(--muted-foreground); font-size:12px; background:var(--muted); border-radius:8px;'>첨부파일 없음</div>", unsafe_allow_html=True)
                        else:
                            st.caption(f"최신 버전 v{latest_v} 파일")
                            for f_idx, f_info in enumerate(existing_files):
                                _render_file_box(item, f_info, f"dl_{item['id']}_{f_idx}")

                    if can_manage:
                        m_col1, m_col2, m_col3, m_col4 = st.columns([1.3, 1.3, 1.3, 1.6])
                        with m_col4:
                            if st.button("새 버전 업로드", key=f"newver_open_{item['id']}", width="stretch"):
                                st.session_state[f"newver_toggle_{item['id']}"] = not st.session_state.get(f"newver_toggle_{item['id']}", False)
                        with m_col1:
                            edit_toggle_key = f"edit_toggle_{item['id']}"
                            if st.button("내용 수정", key=f"edit_open_{item['id']}", width="stretch"):
                                st.session_state[edit_toggle_key] = not st.session_state.get(edit_toggle_key, False)
                        with m_col2:
                            if not item.get('completed_at'):
                                if st.button("완료 처리", key=f"complete_{item['id']}", width="stretch"):
                                    completed_time = now_kst().strftime("%Y-%m-%d %H:%M")
                                    item['completed_at'] = completed_time
                                    record_timeline_completion(item)
                                    save_data(st.session_state['app_data'])
                                    if st.session_state.get('last_save_status') != "fail":
                                        st.success("완료 처리되었습니다. 제작 타임라인에 기록됩니다.")
                                        st.rerun()
                            else:
                                if st.button("완료 취소", key=f"uncomplete_{item['id']}", width="stretch"):
                                    item['completed_at'] = None
                                    save_data(st.session_state['app_data'])
                                    if st.session_state.get('last_save_status') != "fail":
                                        st.success("완료 상태가 취소되어 다시 진행중으로 표시됩니다.")
                                        st.rerun()
                        with m_col3:
                            with st.popover("산출물 삭제", width="stretch"):
                                st.markdown("**정말 삭제하시겠습니까?**<br>관련 피드백과 이슈도 모두 삭제됩니다.", unsafe_allow_html=True)
                                if st.button("네, 삭제합니다", key=f"del_confirm_{item['id']}", type="primary", width="stretch"):
                                    files_to_delete = item.get("files", [])
                                    if not files_to_delete and item.get("file_url"):
                                        files_to_delete = [{"file_url": item["file_url"]}]
                                        
                                    for f_info in files_to_delete:
                                        if f_info.get('file_url'):
                                            delete_from_gdrive(f_info['file_url'])
                                        
                                    st.session_state['app_data']['repository'] = [
                                        p for p in st.session_state['app_data']['repository'] if str(p['id']) != str(item['id'])
                                    ]
                                    save_data(st.session_state['app_data'])
                                    if st.session_state.get('last_save_status') != "fail":
                                        st.success("삭제했어요.")
                                        st.rerun()

                    if can_manage and st.session_state.get(f"edit_toggle_{item['id']}", False):
                        with st.form(f"edit_form_{item['id']}"):
                            edit_title = st.text_input("프로젝트 명 수정", value=item['title'])
                            edit_desc = st.text_area("설명 수정", value=item['desc'])
                            
                            st.markdown("###### 첨부파일 관리")
                            _lv = _latest_version(item)
                            st.caption(f"최신 버전(v{_lv})의 파일을 관리합니다. 이전 버전은 아래 '버전 기록'에서 확인할 수 있습니다.")
                            existing_files_for_edit = [{k: v for k, v in f.items() if k != 'file_data'} for f in _files_of_version(item, _lv)]
                            other_entries = [f for f in (item.get("files", []) or []) if isinstance(f, dict) and not f.get("is_thumb") and _file_version(f) != _lv]
                            thumb_entries = [f for f in (item.get("files", []) or []) if isinstance(f, dict) and f.get("is_thumb")]
                            
                            del_flags = []
                            if existing_files_for_edit:
                                st.caption("아래 목록에서 체크한 파일은 저장 시 **삭제**됩니다.")
                                for i, f_info in enumerate(existing_files_for_edit):
                                    del_flags.append(st.checkbox(f"[삭제] {f_info.get('filename')}", key=f"del_{item['id']}_{i}"))
                            else:
                                st.caption("기존 첨부파일이 없습니다.")
                            
                            new_uploads = st.file_uploader("새 파일 추가 (여러 개 선택 가능)", accept_multiple_files=True, key=f"new_up_{item['id']}")
                            st.markdown("###### 대표 이미지")
                            new_thumb = st.file_uploader("대표 이미지 변경 (선택)", type=["png", "jpg", "jpeg", "webp", "gif"], key=f"new_thumb_{item['id']}")
                            remove_thumb = st.checkbox("현재 대표 이미지 삭제", key=f"del_thumb_{item['id']}") if thumb_entries else False
                            save_edit_btn = st.form_submit_button("수정 내용 저장", type="primary")
                            
                            if save_edit_btn:
                                with st.spinner("변경사항을 저장하고 파일을 업데이트 중입니다..."):
                                    updated_files = []
                                    for i, f_info in enumerate(existing_files_for_edit):
                                        if del_flags[i]:
                                            if f_info.get('file_url'):
                                                delete_from_gdrive(f_info['file_url'])
                                        else:
                                            updated_files.append(f_info)
                                    
                                    for uf in new_uploads:
                                        try:
                                            new_url = upload_to_gdrive_and_get_link(uf)
                                            _meta = _version_meta(item, _lv)
                                            updated_files.append({"filename": uf.name, "file_url": new_url, "version": _lv,
                                                                  "version_note": _meta.get("version_note", ""),
                                                                  "version_date": _meta.get("version_date", ""),
                                                                  "version_author": _meta.get("version_author", "")})
                                        except Exception as e:
                                            st.error(f"'{uf.name}' 업로드 실패: {e}")
                                    
                                    item['title'] = edit_title
                                    item['desc'] = edit_desc
                                    item['filename'] = updated_files[0]['filename'] if updated_files else ""
                                    item['file_url'] = updated_files[0]['file_url'] if updated_files else ""

                                    final_thumbs = thumb_entries
                                    if new_thumb is not None or remove_thumb:
                                        for t in thumb_entries:
                                            if t.get('file_url'):
                                                delete_from_gdrive(t['file_url'])
                                        final_thumbs = []
                                        if new_thumb is not None:
                                            try:
                                                final_thumbs = [{"filename": new_thumb.name, "file_url": upload_to_gdrive_and_get_link(new_thumb), "is_thumb": True}]
                                            except Exception as e:
                                                st.error(f"대표 이미지 업로드 실패: {e}")
                                    item['files'] = other_entries + updated_files + final_thumbs
                                    
                                    save_data(st.session_state['app_data'])
                                    if st.session_state.get('last_save_status') != "fail":
                                        st.session_state[f"edit_toggle_{item['id']}"] = False
                                        st.success("수정했어요.")
                                        st.rerun()

                    if can_manage and st.session_state.get(f"newver_toggle_{item['id']}", False):
                        _next_v = _latest_version(item) + 1
                        with st.form(f"newver_form_{item['id']}", clear_on_submit=True):
                            st.markdown(f"###### 새 버전 업로드 (v{_next_v})")
                            st.caption("새로 올린 파일이 최신 버전(v%d)이 되고, 이전 버전은 '버전 기록'에 그대로 보관됩니다." % _next_v)
                            ver_note = st.text_area("변경 내용 (릴리스 노트)", placeholder="예: 학과코드 대조 로직 수정, 오류 3건 해결")
                            ver_files = st.file_uploader("새 버전 파일 (여러 개 선택 가능)", accept_multiple_files=True, key=f"newver_files_{item['id']}")
                            ver_submit = st.form_submit_button(f"v{_next_v} 배포하기", type="primary")
                            if ver_submit:
                                if not ver_files:
                                    st.error("새 버전 파일을 첨부해 주세요.")
                                else:
                                    with st.spinner("새 버전을 업로드 중입니다..."):
                                        _now = now_kst().strftime("%Y-%m-%d %H:%M")
                                        new_entries = []
                                        for uf in ver_files:
                                            try:
                                                new_entries.append({
                                                    "filename": uf.name,
                                                    "file_url": upload_to_gdrive_and_get_link(uf),
                                                    "version": _next_v,
                                                    "version_note": ver_note.strip(),
                                                    "version_date": _now,
                                                    "version_author": str(st.session_state.get('user_id', ''))
                                                })
                                            except Exception as e:
                                                st.error(f"'{uf.name}' 업로드 실패: {e}")
                                        if new_entries:
                                            base_files = [f for f in (item.get("files", []) or []) if isinstance(f, dict)]
                                            if not base_files and item.get("filename"):
                                                base_files = [{"filename": item["filename"], "file_url": item.get("file_url"), "version": 1}]
                                            item['files'] = base_files + new_entries
                                            item['filename'] = new_entries[0]['filename']
                                            item['file_url'] = new_entries[0]['file_url']
                                            save_data(st.session_state['app_data'])
                                            if st.session_state.get('last_save_status') != "fail":
                                                st.session_state[f"newver_toggle_{item['id']}"] = False
                                                st.success(f"v{_next_v}을 배포했어요.")
                                                st.rerun()

                    _all_versions = _version_numbers(item)
                    with st.expander(f"버전 기록 ({len(_all_versions)}개)"):
                        for _v in _all_versions:
                            _m = _version_meta(item, _v)
                            _tag = " · 최신" if _v == _all_versions[0] else ""
                            _date = _m.get("version_date") or (item.get("date", "") if _v == 1 else "")
                            _who = get_display_name(_m.get("version_author") or item.get("author", ""))
                            _note = _m.get("version_note") or ("최초 등록" if _v == 1 else "")
                            st.markdown(f"**v{_v}{_tag}** · {_date} · {_html.escape(str(_who))}")
                            if _note:
                                st.caption(_html.escape(str(_note)))
                            _vf = _files_of_version(item, _v)
                            _cols = st.columns(min(3, max(1, len(_vf))))
                            for _i, _f in enumerate(_vf):
                                with _cols[_i % len(_cols)]:
                                    _render_file_box(item, _f, f"hv_{item['id']}_{_v}_{_i}")
                            st.markdown("---")

                    st.write("")

                    with st.expander(f"피드백 및 토론 ({len(item['feedbacks'])}건)"):
                        
                        if not ai_privacy_ack:
                            st.caption("AI 분석을 사용하려면 위의 개인정보 보호 안내를 먼저 확인해 주세요.")
                        if st.button(
                            "AI 어시스턴트 분석 및 피드백 요청",
                            key=f"ai_btn_{item['id']}",
                            width="stretch",
                            disabled=not ai_privacy_ack
                        ):
                            placeholder = st.empty()
                            with placeholder.container():
                                st.info("AI 어시스턴트가 업로드된 파일의 형식과 내용을 분석하여 답변을 생성하고 있습니다. 잠시만 기다려 주세요.")
                                with st.chat_message("assistant"):
                                    analysis_files = _files_of_version(item, _latest_version(item)) if item.get('files') else item.get('files', [])
                                    if not analysis_files and item.get('filename'):
                                        analysis_files = [{
                                            "filename": item.get('filename', ''),
                                            "file_url": item.get('file_url'),
                                            "file_data": item.get('file_data', b"")
                                        }]

                                    st.caption("파일 형식과 내부 구조를 먼저 확인한 뒤, 근거가 있는 내용만 분석합니다.")
                                    stream_gen = generate_ai_feedback_stream(
                                        item['title'],
                                        item['desc'],
                                        files=analysis_files
                                    )
                                    ai_reply = st.write_stream(stream_gen)

                            if ai_reply:
                                item['feedbacks'].append({
                                    "user": "AI 어시스턴트",
                                    "time": now_kst().strftime("%Y-%m-%d %H:%M"),
                                    "text": ai_reply
                                })
                                save_data(st.session_state['app_data'])
                                if st.session_state.get('last_save_status') != "fail":
                                    st.rerun()

                        for f_idx, fb in enumerate(item['feedbacks']):
                            fb_display_name = get_display_name(fb['user'])
                            safe_text = _fmt_text(fb['text'])

                            fb_col1, fb_col2 = st.columns([8.8, 1.2])
                            with fb_col1:
                                if fb['user'] == "AI 어시스턴트":
                                    render_ai_feedback_card(fb['text'], fb['time'])
                                    st.caption("AI 피드백에 대한 의견")
                                    with st.form(key=f"ai_feedback_comment_form_{item['id']}_{f_idx}", clear_on_submit=True):
                                        ai_followup_input = st.text_input(
                                            "AI 피드백에 대한 의견",
                                            placeholder="이 분석 결과에 대해 추가로 묻거나 의견을 남겨주세요.",
                                            label_visibility="collapsed"
                                        )
                                        ai_followup_submit = st.form_submit_button(
                                            "AI에게 답변 요청",
                                            width="stretch",
                                            disabled=not ai_privacy_ack
                                        )

                                    if ai_followup_submit and ai_followup_input.strip():
                                        followup_comment = ai_followup_input.strip()
                                        item['feedbacks'].append({
                                            "user": st.session_state.get('user_id', '익명'),
                                            "time": now_kst().strftime("%Y-%m-%d %H:%M"),
                                            "text": followup_comment
                                        })
                                        st.info("AI 어시스턴트가 해당 피드백과 의견을 바탕으로 맞춤형 답변을 생성하고 있습니다. 잠시만 기다려 주세요.")
                                        followup_placeholder = st.empty()
                                        with followup_placeholder.container():
                                            with st.chat_message("assistant"):
                                                followup_reply = st.write_stream(
                                                    generate_ai_followup_stream(
                                                        item['title'],
                                                        item['desc'],
                                                        fb.get('text', ''),
                                                        followup_comment
                                                    )
                                                )
                                        if followup_reply:
                                            item['feedbacks'].append({
                                                "user": "AI 어시스턴트",
                                                "time": now_kst().strftime("%Y-%m-%d %H:%M"),
                                                "text": followup_reply
                                            })
                                        save_data(st.session_state['app_data'])
                                        if st.session_state.get('last_save_status') != "fail":
                                            st.rerun()
                                else:
                                    st.markdown(f"<div style='background-color:var(--muted); padding:10px 12px; border-radius:8px; margin-bottom:6px; border-left:3px solid var(--accent);'><b style='color:var(--foreground);'>{fb_display_name}</b> <span style='color:var(--muted-foreground); font-size:11px;'>({fb['time']})</span><div style='margin-top:4px; font-size:13px; line-height:1.5;'>{safe_text}</div></div>", unsafe_allow_html=True)
                                    
                            with fb_col2:
                                if is_admin or current_user_str == str(fb.get('user', '')).strip():
                                    if st.button("삭제", key=f"del_fb_{item['id']}_{f_idx}", width="stretch"):
                                        item['feedbacks'].pop(f_idx)
                                        save_data(st.session_state['app_data'])
                                        if st.session_state.get('last_save_status') != "fail":
                                            st.rerun()

                        st.markdown("##### 일반 의견 및 토론")
                        st.caption("특정 AI 피드백이 아닌 프로젝트 전반에 대한 의견을 남기는 공간입니다.")
                        with st.form(key=f"fb_form_{item['id']}", clear_on_submit=True):
                            fb_input = st.text_input(
                                "일반 의견을 남겨주세요",
                                placeholder="프로젝트 전반에 대한 의견을 입력하세요."
                            )
                            fb_submit = st.form_submit_button("피드백 등록")

                        if fb_submit and fb_input.strip():
                            item['feedbacks'].append({
                                "user": st.session_state.get('user_id', '익명'),
                                "time": now_kst().strftime("%Y-%m-%d %H:%M"),
                                "text": fb_input.strip()
                            })
                            save_data(st.session_state['app_data'])
                            if st.session_state.get('last_save_status') != "fail":
                                st.rerun()

                    item_issues = item.get('issues', [])
                    open_cnt = len([i for i in item_issues if i.get('status') == '진행중'])
                    done_cnt = len([i for i in item_issues if i.get('status') == '완료'])
                    with st.expander(f"이슈 ({len(item_issues)}건 · 진행중 {open_cnt} / 완료 {done_cnt})"):
                        if not item_issues:
                            st.caption("등록된 이슈가 없습니다.")
                        for iss in item_issues:
                            badge_class = "issue-badge-open" if iss.get('status') == '진행중' else "issue-badge-done"
                            iss_author_name = get_display_name(iss.get('author', ''))
                            ic1, ic2, ic3 = st.columns([4.5, 1.1, 1.1])
                            with ic1:
                                st.markdown(
                                    f"<span class='{badge_class}'>{iss.get('status')}</span> "
                                    f"<b>{iss.get('title')}</b> "
                                    f"<span style='color:var(--muted-foreground); font-size:11px;'>· {iss_author_name} · {iss.get('date')}</span>",
                                    unsafe_allow_html=True
                                )
                            with ic2:
                                if can_manage:
                                    toggle_label = "완료 처리" if iss.get('status') == '진행중' else "재오픈"
                                    if st.button(toggle_label, key=f"issue_toggle_{item['id']}_{iss['id']}", width="stretch"):
                                        iss['status'] = '완료' if iss.get('status') == '진행중' else '진행중'
                                        save_data(st.session_state['app_data'])
                                        if st.session_state.get('last_save_status') != "fail":
                                            st.rerun()
                            with ic3:
                                if is_user_admin(current_user_id):
                                    if st.button("삭제", key=f"issue_del_{item['id']}_{iss['id']}", width="stretch"):
                                        item['issues'] = [i for i in item_issues if i['id'] != iss['id']]
                                        save_data(st.session_state['app_data'])
                                        if st.session_state.get('last_save_status') != "fail":
                                            st.success("이슈가 삭제되었습니다.")
                                            st.rerun()

                        new_issue_title = st.text_input("새 이슈 제목", key=f"issue_in_{item['id']}", placeholder="예: 다운로드 버튼 클릭 시 오류 발생")
                        if st.button("이슈 등록", key=f"issue_btn_{item['id']}"):
                            if new_issue_title.strip():
                                existing_issue_ids = [i['id'] for i in item_issues] if item_issues else [0]
                                new_issue_id = max(existing_issue_ids) + 1 if existing_issue_ids else 1
                                item_issues.append({
                                    "id": new_issue_id,
                                    "title": new_issue_title.strip(),
                                    "status": "진행중",
                                    "author": st.session_state.get('user_id', '익명'),
                                    "date": now_kst().strftime("%Y-%m-%d %H:%M")
                                })
                                item['issues'] = item_issues
                                save_data(st.session_state['app_data'])
                                if st.session_state.get('last_save_status') != "fail":
                                    st.rerun()
                            else:
                                st.warning("이슈 제목을 입력해 주세요.")

                    st.markdown("</div>", unsafe_allow_html=True)

            if view_mode == "목록" and len(filtered_repo) > list_limit:
                if st.button(f"더 보기 (남은 {len(filtered_repo) - list_limit}개)", key="list_more", width="stretch"):
                    st.session_state["list_limit"] = list_limit + 5
                    st.rerun()

    # ---------------- 탭 3: 계정 관리 및 부서 설정 (관리자 전용) ----------------
    elif selected_tab == "계정 관리" and is_admin:
        st.markdown("### 시스템 계정 관리")
        users_db = st.session_state['app_data']['users_db']

        users_rows = []
        for uid, uinfo in users_db.items():
            users_rows.append({
                "사용자 ID": uid,
                "부서명": uinfo.get("dept", ""),
                "담당자명": uinfo.get("manager", ""),
                "비밀번호": uinfo.get("password", ""),
                "권한": "관리자" if uinfo.get("role") == "admin" else "일반",
                "승인 여부": "승인됨" if uinfo.get("approved", True) else "대기중",
                "조사 제출": "완료" if uinfo.get("survey_completed", False) else "미제출"
            })
        users_df = pd.DataFrame(users_rows)
        st.dataframe(users_df, width="stretch", hide_index=True)

        st.markdown("#### 회원가입 승인 대기 목록")
        pending_users = [uid for uid, uinfo in users_db.items() if not uinfo.get("approved", True)]
        if not pending_users:
            st.info("승인 대기 중인 계정이 없습니다.")
        else:
            for uid in pending_users:
                uinfo = users_db[uid]
                with st.container(border=True):
                    c1, c2 = st.columns(2)
                    with c1:
                        st.markdown(f"**{uid}** ({uinfo.get('dept', '-')} / {uinfo.get('manager', '-')})")
                    with c2:
                        if st.button("승인", key=f"approve_{uid}", width="stretch"):
                            st.session_state['app_data']['users_db'][uid]["approved"] = True
                            save_data(st.session_state['app_data'])
                            if st.session_state.get('last_save_status') != "fail":
                                st.success(f"[{uid}] 계정이 승인되었습니다.")
                                st.rerun()

        st.markdown("---")
        st.markdown("#### 관리자 권한 부여 / 해제")
        non_root_users = [uid for uid in users_db.keys() if uid != 'admin']
        if not non_root_users:
            st.info("권한을 부여할 다른 계정이 없습니다.")
        else:
            for uid in non_root_users:
                uinfo = users_db[uid]
                current_role = uinfo.get("role", "user")
                with st.container(border=True):
                    rc1, rc2, rc3 = st.columns(3)
                    with rc1:
                        role_badge_class = "role-badge-admin" if current_role == "admin" else "role-badge-user"
                        role_label = "관리자" if current_role == "admin" else "일반 사용자"
                        st.markdown(
                            f"**{uid}** ({uinfo.get('dept', '-')} / {uinfo.get('manager', '-')}) "
                            f"<span class='{role_badge_class}'>{role_label}</span>",
                            unsafe_allow_html=True
                        )
                    with rc2:
                        if current_role != "admin":
                            if st.button("관리자로 지정", key=f"grant_admin_{uid}", width="stretch"):
                                st.session_state['app_data']['users_db'][uid]["role"] = "admin"
                                save_data(st.session_state['app_data'])
                                if st.session_state.get('last_save_status') != "fail":
                                    st.success(f"[{uid}] 계정에 관리자 권한이 부여되었습니다.")
                                    st.rerun()
                    with rc3:
                        if current_role == "admin":
                            if st.button("권한 해제", key=f"revoke_admin_{uid}", width="stretch"):
                                st.session_state['app_data']['users_db'][uid]["role"] = "user"
                                save_data(st.session_state['app_data'])
                                if st.session_state.get('last_save_status') != "fail":
                                    st.success(f"[{uid}] 계정의 관리자 권한이 해제되었습니다.")
                                    st.rerun()

        st.markdown("---")
        st.markdown("#### 사용자 계정 삭제")
        target_user = st.selectbox("삭제할 사용자 선택", options=[u for u in users_db.keys() if u != 'admin'])
        if st.button("선택 계정 삭제"):
            if target_user in st.session_state['app_data']['users_db']:
                del st.session_state['app_data']['users_db'][target_user]
                if 'deleted_ids' not in st.session_state['app_data']:
                    st.session_state['app_data']['deleted_ids'] = []
                if target_user not in st.session_state['app_data']['deleted_ids']:
                    st.session_state['app_data']['deleted_ids'].append(target_user)
                save_data(st.session_state['app_data'])
                if st.session_state.get('last_save_status') != "fail":
                    st.success(f"사용자 [{target_user}] 계정이 삭제되었습니다.")
                    st.rerun()

        st.markdown("---")
        st.markdown("### 사이드바 [부서] 필터 항목 구성")
        current_cats = st.session_state['app_data'].get('categories', ["전체", "교무처", "학생처", "총무처", "기획처", "단과대학", "기타"])
        st.write("현재 등록된 부서 목록:", current_cats)

        new_cat_input = st.text_input("추가할 새로운 부서명 입력", placeholder="예: 산학협력단")
        if st.button("부서 추가"):
            if new_cat_input and new_cat_input not in current_cats:
                st.session_state['app_data']['categories'].append(new_cat_input)
                save_data(st.session_state['app_data'])
                if st.session_state.get('last_save_status') != "fail":
                    st.success(f"부서 [{new_cat_input}]가 추가되었습니다.")
                    st.rerun()

        rem_cat = st.selectbox("삭제할 부서 선택", options=[c for c in current_cats if c != '전체'])
        if st.button("선택 부서 삭제"):
            if rem_cat in st.session_state['app_data']['categories']:
                st.session_state['app_data']['categories'].remove(rem_cat)
                save_data(st.session_state['app_data'])
                if st.session_state.get('last_save_status') != "fail":
                    st.success(f"부서 [{rem_cat}]가 삭제되었습니다.")
                    st.rerun()

        st.markdown("---")
        st.markdown("### 시스템 진단 로그")
        st.caption(f"현재 db_mode: **{st.session_state.get('db_mode', '알 수 없음')}**")
        debug_log = st.session_state.get('gsheets_debug_log', [])
        if debug_log:
            for level, line in debug_log:
                if level == "error":
                    st.error(line)
                elif level == "warn":
                    st.warning(line)
                else:
                    st.info(line)
        else:
            st.write("진단 로그가 없습니다.")

    # ---------------- 탭 4: 현황 조사 제출 내역 (관리자 전용) ----------------
    elif selected_tab == "현황 조사 제출 관리" and is_admin:
        st.markdown("부서별 자동화 대상 업무 현황조사 제출 내역")
        st.caption("회원가입 후 최초 로그인 시 제출받은 현황조사 데이터입니다.")
        
        survey_list = st.session_state['app_data'].get('survey', [])
        if not survey_list:
            st.info("아직 제출된 현황조사 데이터가 없습니다.")
        else:
            survey_df = pd.DataFrame(survey_list)
            if "User_ID" in survey_df.columns:
                survey_df["User_ID"] = survey_df["User_ID"].astype(str)
            st.markdown(f"**총 제출 건수:** {len(survey_df)}건")
            st.dataframe(survey_df, width="stretch", hide_index=True)
            
            csv_data = survey_df.to_csv(index=False).encode('utf-8-sig')
            st.download_button(
                label="CSV 파일 다운로드",
                data=csv_data,
                file_name=f"자동화대상업무_현황조사_{now_kst().strftime('%Y%m%d')}.csv",
                mime="text/csv",
                width="stretch"
            )


def show_sidebar():
    with st.sidebar:
        col_side1, col_side2, col_side3 = st.columns(3)
        with col_side2:
            safe_show_logo(width="stretch")
        st.markdown("<h3 style='text-align:center;'>AI 교육혁신처 실험실 포털</h3>", unsafe_allow_html=True)
        st.markdown("---")

        cat_options = st.session_state['app_data'].get('categories', ["전체", "교무처", "학생처", "총무처", "기획처", "단과대학", "기타"])

        with st.form(key=f"sidebar_search_form_{_reset_suffix}"):
            st.selectbox("부서", options=cat_options, key=_cat_key)
            st.selectbox("정렬 기준", ["최근 활동순", "이슈 많은순"], key=_sort_key)
            st.text_input("검색어 (입력 후 Enter)", placeholder="프로젝트 검색...", key=_kw_key)
            
            cb1, cb2 = st.columns(2)
            with cb1:
                search_btn = st.form_submit_button("검색", width="stretch")
            with cb2:
                reset_btn = st.form_submit_button("초기화", width="stretch")
                
        if search_btn:
            st.session_state['repo_page'] = 1
            st.session_state['dashboard_page'] = 1
            st.rerun()
            
        if reset_btn:
            st.session_state['filter_reset_counter'] += 1
            st.session_state['repo_page'] = 1
            st.session_state['dashboard_page'] = 1
            st.rerun()

        st.markdown("<br><br>", unsafe_allow_html=True)
        st.markdown("""
            <div class='sidebar-brand-card'>
                <h4 style='color: var(--foreground); margin-bottom: 5px;'>AI 교육혁신처 실험실 포털</h4>
                <p style='font-size: 13px; color: var(--muted-foreground);'>대학 직원이 현장의 불편을 AI로 해결하는 실험 공간</p>
                <div class='tag'>Idea to Impact</div>
            </div>
        """, unsafe_allow_html=True)


if not st.session_state['logged_in']:
    st.markdown("<style>[data-testid='stSidebar'] {display: none;}</style>", unsafe_allow_html=True)
    show_login_page()
else:
    user_id = st.session_state.get('user_id')
    users_db = st.session_state['app_data'].get('users_db', {})
    uinfo = users_db.get(user_id, {})
    is_completed = bool(uinfo.get('survey_completed', False))

    if st.session_state.get('show_survey_success', False):
        st.markdown("<style>[data-testid='stSidebar'] {display: none;}</style>", unsafe_allow_html=True)
        show_survey_page()
    elif not is_completed:
        st.markdown("<style>[data-testid='stSidebar'] {display: none;}</style>", unsafe_allow_html=True)
        if st.session_state.get('show_abnormal_popup', False):
            show_abnormal_access_dialog()
        show_survey_page()
    else:
        show_sidebar()
        show_main_page()
