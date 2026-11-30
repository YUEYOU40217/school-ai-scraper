import os
import glob
import json
import random
import re
import uuid
import time
from google import genai
from google.genai import types
from google.genai import errors as genai_errors

# ── 模型設定 ─────────────────────────────────────────────
# 由上往下用：前一個「今日額度用完 / 沒額度 / 一直失敗」就自動換下一個。
# 氫 = gemini-4-hydrogen：吃 "low" / "medium" / "high" / "xhigh"，預設 high（最慢）。
#   一定要明寫 "low"；填 "minimal" 會回 400。HTML 轉 JSONL 用 low 就夠。
# flash-lite 當備胎：thinking=None 就是舊版的跑法（幾分鐘跑完）。
MODEL_CHAIN = [
    {"name": "gemini-4-hydrogen", "thinking": "low"},
    {"name": "gemini-3.1-flash-lite", "thinking": None},
]
MODEL_NAME = MODEL_CHAIN[0]["name"]  # 相容舊程式：別的檔案若有讀 MODEL_NAME 不會壞

MIN_INTERVAL = 4.5         # 兩次請求「開始」至少隔幾秒；請求本身花的時間也算進去，不會白等
MAX_ATTEMPTS = 3           # 同一頁、同一模型遇到 5xx / 每分鐘限流，最多試幾次
MAX_CONSECUTIVE_FAIL = 3   # 連續幾頁失敗就先停，不要空等一小時
DEAD_COOLDOWN = 3600       # 模型被判定沒額度後，幾秒內不再碰它（跨學校共用）
BUSY_COOLDOWN = 300        # 模型連續過載（5xx）放棄後，幾秒內先跳過它

ai_client = None
_dead_until = {}           # 模型名稱 → 在這個時間點之前都跳過
_last_call_ts = 0.0


class AllModelsDown(Exception):
    """MODEL_CHAIN 全部沒額度 / 沒權限，再打也是白等。"""


DOMAIN_MAP = {
    "正修科技大學": "https://www.csu.edu.tw",
    "國立高雄科技大學": "https://www.nkust.edu.tw"
}

def init_ai(api_key):
    global ai_client
    if api_key:
        try:
            ai_client = genai.Client(api_key=api_key)
            return True
        except Exception as e:
            print(f"[錯誤] AI 初始化失敗: {e}")
            return False
    return False

def clean_ai_response(text):
    text = text.strip()
    text = re.sub(r"^```[a-zA-Z]*\n", "", text)
    text = re.sub(r"\n```$", "", text)
    return text.strip()

def clean_url(url):
    if not url:
        return ""
    url = url.strip()
    match = re.search(r'(/(p|var)/.+)$', url)
    return match.group(1) if match else url

def sanitize_link(raw_link, site_name):
    """【核心淨水器】過濾空白字元並將相對路徑轉換為絕對網址"""
    if not raw_link:
        return ""

    clean_link = raw_link.strip().replace(" ", "").replace("%20", "")

    if clean_link.startswith("http"):
        return clean_link

    base_domain = DOMAIN_MAP.get(site_name, "https://")
    if clean_link.startswith("/"):
        return base_domain + clean_link
    else:
        return base_domain + "/" + clean_link

def get_stable_uuid(link, title):
    seed = clean_url(link)
    if not seed or len(seed) < 5:
        seed = title.strip()

    seed = "csu_scraper_" + seed
    return str(uuid.uuid5(uuid.NAMESPACE_URL, seed))

# ── 呼叫 Gemini：看懂 429、該等就等、該換就換 ─────────────────

def _is_dead(name):
    return _dead_until.get(name, 0) > time.monotonic()

def _mark_dead(name, seconds=DEAD_COOLDOWN):
    _dead_until[name] = time.monotonic() + seconds

def _pace():
    """距離上一次請求開始不足 MIN_INTERVAL 才補睡。"""
    global _last_call_ts
    wait = MIN_INTERVAL - (time.monotonic() - _last_call_ts)
    if wait > 0:
        time.sleep(wait)
    _last_call_ts = time.monotonic()

def _server_retry_delay(msg):
    """Google 的 429 會附建議等待秒數（'Please retry in 43.1s' / retryDelay: '43s'）。"""
    m = re.search(r"retry in ([\d.]+)s", msg) or re.search(r"retryDelay['\"]?\s*:\s*['\"]([\d.]+)s", msg)
    return float(m.group(1)) if m else None

def _is_hopeless_quota(msg):
    """PerDay = 今日額度用完（太平洋時間午夜才重置）；limit: 0 = 這個模型在你的方案沒額度。等幾分鐘都沒用。"""
    return "PerDay" in msg or re.search(r"limit:\s*0\b", msg) is not None

def _brief(msg):
    """從又臭又長的錯誤訊息挑重點：撞到哪個配額、上限多少、建議等幾秒。"""
    parts = sorted(set(re.findall(r"quotaId['\"]?\s*:\s*['\"]([\w\-]+)", msg)))
    m = re.search(r"limit:\s*(\d+)", msg)
    if m:
        parts.append(f"limit {m.group(1)}")
    delay = _server_retry_delay(msg)
    if delay:
        parts.append(f"建議等 {delay:.0f}s")
    return "、".join(parts) if parts else msg[:300]

def _build_config(thinking):
    if not thinking:
        return None
    return types.GenerateContentConfig(
        thinking_config=types.ThinkingConfig(thinking_level=thinking)
    )

def _call_with_fallback(prompt):
    """成功回傳文字；這一頁真的不行回傳 None；所有模型都沒額度就丟 AllModelsDown。"""
    for model in MODEL_CHAIN:
        name = model["name"]
        if _is_dead(name):
            continue
        config = _build_config(model["thinking"])

        for attempt in range(1, MAX_ATTEMPTS + 1):
            _pace()
            started = time.monotonic()
            try:
                response = ai_client.models.generate_content(
                    model=name,
                    contents=prompt,
                    config=config
                )
                text = clean_ai_response(response.text or "")
                if not text:
                    print(f"      [空回應] {name} 沒回傳內容 → 換下一個模型")
                    break
                print(f"      [完成] {name}，{time.monotonic() - started:.1f} 秒")
                return text

            except genai_errors.APIError as e:
                code = e.code or 0
                msg = str(e)

                if code == 429 and _is_hopeless_quota(msg):
                    print(f"      [額度用完] {name}（{_brief(msg)}）→ 先停用它，換下一個模型")
                    _mark_dead(name)
                    break

                if code in (403, 404):
                    print(f"      [不能用 {code}] {name}：{msg[:200]} → 先停用它，換下一個模型")
                    _mark_dead(name)
                    break

                if code == 429 or code >= 500:
                    if attempt == MAX_ATTEMPTS:
                        print(f"      [放棄] {name} 連續 {attempt} 次 {code}（{_brief(msg)}）→ 換下一個模型")
                        if code >= 500:
                            _mark_dead(name, BUSY_COOLDOWN)  # 一直過載就先別讓後面每頁都再撞一輪
                        break
                    delay = _server_retry_delay(msg) if code == 429 else None
                    wait = (delay + 1) if delay else min(60, 5 * 2 ** attempt) + random.uniform(0, 2)
                    label = "每分鐘限流" if code == 429 else "伺服器忙碌"
                    print(f"      [{label} {code}] {name}（{_brief(msg)}）→ {wait:.0f} 秒後重試 ({attempt + 1}/{MAX_ATTEMPTS})")
                    time.sleep(wait)
                    continue

                # 400 之類：通常是這一頁內容本身的問題，換模型也一樣
                print(f"      [錯誤 {code}] {name}：{msg[:300]}")
                return None

            except Exception as e:
                # 網路斷線、逾時等
                if attempt == MAX_ATTEMPTS:
                    print(f"      [放棄] {name} 連線錯誤：{e} → 換下一個模型")
                    _mark_dead(name, BUSY_COOLDOWN)
                    break
                wait = 5 * 2 ** attempt
                print(f"      [連線錯誤] {name}：{e} → {wait} 秒後重試 ({attempt + 1}/{MAX_ATTEMPTS})")
                time.sleep(wait)

    if all(_is_dead(m["name"]) for m in MODEL_CHAIN):
        raise AllModelsDown("所有模型目前都不能用（額度用完或持續過載；每日額度在太平洋時間午夜重置）")
    return None

def process_single_html_with_retry(site_name, file_path):
    with open(file_path, "r", encoding="utf-8") as f:
        html_content = f.read()

    prompt = f"""
你是一個嚴格的網頁資料結構化專家。請將以下 HTML 中的「公告/新聞」提取出來，並「嚴格」遵守 JSONL 格式輸出。

【最高指導原則】：
請逐行掃描 HTML 中的表格或清單列表，絕對不可遺漏任何一筆公告。該頁面上有幾筆公告，你就必須輸出幾行 JSON！

【嚴格輸出格式要求】：
1. 絕對不要包含任何 Markdown 標籤。
2. 第一行是來源統計：
{{"source_name": "{site_name}", "source_link": "該網站網址", "total_count": 0}}
3. 第二行開始，每一行代表一個公告。UUID 請留空。請特別注意標題內的雙引號 (") 必須使用反斜線跳脫 (\\")，以免破壞 JSON 格式！
{{"uuid": "", "date": "YYYY-MM-DD", "short_name": "動態處室與學校縮寫", "title": "公告標題", "link": "完整超連結", "keywords": ["字1", "字2", "字3", "字4", "字5"]}}

【重要原則 - 欄位解析】：
- short_name：請從該公告的「超連結網址」中動態擷取「處室網域.學校網域」。
  * 觀察網址中位於 .edu.tw 前面的主機名稱結構，格式一律取「子網域.學校網域」。
  * 例如網址為 "https://osa.csu.edu.tw/..."，請填 "osa.csu"
  * 例如網址為 "https://general.csu.edu.tw/..."，請填 "general.csu"
  * 例如網址為 "https://www.csu.edu.tw/..."，請填 "www.csu"
  * 例如網址為 "https://www.nkust.edu.tw/..."，請填 "www.nkust"
  * 請依此類推，嚴格根據實際抓取到的網址動態填寫。
- date：請抓取原始 HTML 中的日期。若原始標示為「Nope」，請直接填寫 "Nope"。若為正常日期請盡量轉為 YYYY-MM-DD，若缺少年份請「照實輸出」（後端會自行處理），絕對不要自行補齊年份。
- keywords：陣列【必須且絕對只能剛好是 5 個元素】。
- 【台灣年份與學期對照表 (嚴格遵守，禁止自行計算)】：
  若為純民國年：112年=2023年，113年=2024年，114年=2025年，115年=2026年，116年=2027年。
  若為學年度：113-1=2024, 113-2=2025, 114-1=2025, 114-2=2026, 115-1=2026, 115-2=2027。

待處理 HTML：
--- {os.path.basename(file_path)} ---
{html_content}
"""
    if not ai_client:
        return None

    return _call_with_fallback(prompt)

def merge_and_save_jsonl(site_name, ai_jsonl_chunks, output_file_path):
    existing_items = {}
    metadata = {"source_name": site_name, "source_link": "", "total_count": 0}

    if os.path.exists(output_file_path):
        with open(output_file_path, "r", encoding="utf-8") as f:
            for line in f:
                if not line.strip(): continue
                try:
                    data = json.loads(line)
                    if "link" in data and "uuid" in data:
                        existing_items[data["uuid"]] = data
                    elif "source_name" in data:
                        metadata["source_link"] = data.get("source_link", "")
                except json.JSONDecodeError:
                    pass

    for chunk in ai_jsonl_chunks:
        if not chunk: continue
        for line in chunk.split("\n"):
            if not line.strip(): continue
            try:
                data = json.loads(line)
                if "source_name" in data and not metadata["source_link"]:
                    metadata["source_link"] = data.get("source_link", "")
                elif "link" in data:
                    new_title = data.get("title", "").strip()

                    raw_link = data.get("link", "").strip()
                    new_link = sanitize_link(raw_link, site_name)

                    new_clean_link = clean_url(new_link)

                    matched_uuid = None
                    for old_uuid, old_item in existing_items.items():
                        old_title = old_item.get("title", "").strip()
                        old_clean_link = clean_url(old_item.get("link", ""))
                        if (new_title == old_title) or (new_clean_link and new_clean_link == old_clean_link and len(new_clean_link) > 5):
                            matched_uuid = old_uuid
                            break

                    keywords = data.get("keywords", [])
                    if not isinstance(keywords, list): keywords = []
                    keywords = (keywords + ["公告", "資訊", "校園", "最新消息", "無"])[:5]
                    data["keywords"] = keywords

                    if matched_uuid:
                        data["uuid"] = matched_uuid
                        old_item = existing_items[matched_uuid]

                        # 保留舊有正確日期
                        if old_item.get("date") and old_item["date"] not in ["1970-01-01", "Nope"]:
                            data["date"] = old_item["date"]

                        if old_item.get("keywords"):
                            data["keywords"] = old_item["keywords"]

                        data["link"] = new_link
                        data["title"] = new_title

                        existing_items[matched_uuid] = data
                    else:
                        data["uuid"] = get_stable_uuid(new_link, new_title)

                        # 處理防呆，如果 AI 回傳沒帶 date 欄位，預設給 Nope
                        if "date" not in data or not data["date"]:
                            data["date"] = "Nope"

                        data["link"] = new_link
                        existing_items[data["uuid"]] = data

            except json.JSONDecodeError as e:
                print(f"      [警告] 發現 AI 產生了格式錯誤的 JSON，已跳過該筆: {line[:50]}...")

    unique_items = {item["uuid"]: item for item in existing_items.values()}
    sorted_items = list(unique_items.values())

    # 排序時讓 Nope 沉到底部（date 是 null 或非字串也不會讓整批排序當掉）
    def _sort_key(item):
        d = item.get("date")
        if not isinstance(d, str) or d in ("", "Nope", "1970-01-01"):
            return "0000-00-00"
        return d
    sorted_items.sort(key=_sort_key, reverse=True)

    metadata["total_count"] = len(sorted_items)
    with open(output_file_path, "w", encoding="utf-8") as f:
        f.write(json.dumps(metadata, ensure_ascii=False) + "\n")
        for item in sorted_items:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")

    print(f"   [成功] {site_name} 整合完畢！總計 {len(sorted_items)} 筆公告。")

def run_parser(site_name, site_html_dir, base_jsonl_dir, config_year=None):
    html_files = sorted(glob.glob(os.path.join(site_html_dir, "*.html")))
    if not html_files:
        print(f"   [提示] 找不到 {site_html_dir}/ 內的 HTML，略過。")
        return

    os.makedirs(base_jsonl_dir, exist_ok=True)
    ai_jsonl_chunks = []
    consecutive_fail = 0

    total_files = len(html_files)
    for index, file_path in enumerate(html_files, start=1):
        print(f"      -> [AI 解析中] 正在處理第 {index}/{total_files} 頁網頁原始碼...")
        try:
            result = process_single_html_with_retry(site_name, file_path)
        except AllModelsDown as e:
            print(f"   [中止] {e}。剩下 {total_files - index + 1} 頁這次跳過，已解析的照常存檔。")
            break

        if result:
            ai_jsonl_chunks.append(result)
            consecutive_fail = 0
        else:
            consecutive_fail += 1
            if consecutive_fail >= MAX_CONSECUTIVE_FAIL:
                print(f"   [中止] 連續 {consecutive_fail} 頁失敗，剩下 {total_files - index} 頁這次跳過，已解析的照常存檔。")
                break

    output_file_path = os.path.join(base_jsonl_dir, f"{site_name}.jsonl")
    merge_and_save_jsonl(site_name, ai_jsonl_chunks, output_file_path)
