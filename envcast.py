#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
envcast — 我的私人环保电台（睡前催眠版 / 通勤资讯版）
流程：抓取环保新闻 → LLM写口播稿 → Edge-TTS配音 → 生成私人播客RSS

用法：
  python envcast.py run --edition sleep --offset 0    # 生成一集并重建RSS（sleep=睡前版 commute=通勤版）
  python envcast.py fetch --date 2026-11-29           # 只测试抓取，看各源抓到几条
  python envcast.py audio --text-file x.txt --style sleep --out x.mp3   # 只测试配音
  python envcast.py feed                              # 只重建RSS
  python envcast.py selftest                          # 体检：信源连通性+依赖+LLM配置

环境变量：
  LLM_API_KEY  必填（DeepSeek的key，sk-开头）
  LLM_API_BASE 选填 默认 https://api.deepseek.com
  LLM_MODEL    选填 默认 deepseek-flash（想换旗舰填 deepseek-v4-pro）
  SITE_BASE    选填 音频外链前缀（Actions里自动注入，本地不用管）
"""
import argparse
import asyncio
import html as html_mod
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path
from xml.sax.saxutils import escape

import requests

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent
DOCS = ROOT / "docs"
EP_DIR = DOCS / "episodes"
FEED_DIR = DOCS / "feed"
KB_DIR = ROOT / "kb"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

STYLES = {
    # 睡前版：云健（男低音小说腔），慢、低、平，起催眠作用
    "sleep": {"voice": "zh-CN-YunjianNeural", "rate": "-28%", "pitch": "-6Hz",
              "label": "睡前版", "target_chars": (3200, 4000), "parts": 2},
    # 通勤版：云希（阳光年轻），正常偏快，信息密度高
    "commute": {"voice": "zh-CN-YunxiNeural", "rate": "+10%", "pitch": "+2Hz",
                "label": "通勤版", "target_chars": (2400, 3200), "parts": 1},
}

SOURCES = [
    {"name": "生态环境部", "type": "mee", "url": "https://www.mee.gov.cn/ywdt/hjywnews/",
     "base": "https://www.mee.gov.cn/ywdt/hjywnews/", "tag": "政策发布"},
    {"name": "中国水网", "type": "e20", "url": "https://www.h2o-china.com/news/",
     "base": "https://www.h2o-china.com", "tag": "水务行业"},
    {"name": "中国固废网", "type": "e20", "url": "https://www.solidwaste.com.cn/news/",
     "base": "https://www.solidwaste.com.cn", "tag": "固废行业"},
    {"name": "中国大气网", "type": "e20", "url": "https://www.chndaqi.com/",
     "base": "https://www.chndaqi.com", "tag": "大气行业"},
]

# 领导活动/会议礼仪类新闻没有信息增量，抓到即弃
LEADER_RE = re.compile(
    r"调研|视察|会见|座谈|率队|看望|走访|慰问|出席|学习贯彻|(党组|党委)(召开|会议|理论学习)|宣讲")

E20_RE = re.compile(r'<a[^>]+href="((?:https?://[^"]*?)?/news/(\d+)\.html)"[^>]*>\s*([^<>]{10,80}?)\s*</a>')
MEE_RE = re.compile(r'<a[^>]+href="\./\d{6}/t(\d{8})_(\d+)\.shtml"[^>]*>\s*([^<>]{6,100}?)\s*</a>')


def log(msg):
    print(f"[envcast] {msg}", flush=True)


def http_get(url, timeout=25, retries=2):
    last = None
    for i in range(retries + 1):
        try:
            r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
                             timeout=timeout)
            r.raise_for_status()
            # 服务器不标编码时 requests 默认按 latin-1 解码，中文会全变乱码；改按内容检测
            if "charset" not in (r.headers.get("Content-Type") or "").lower():
                r.encoding = r.apparent_encoding or "utf-8"
            return r.text
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"GET {url} 失败: {last}")


def clean_title(t):
    t = html_mod.unescape(t).strip()
    return re.sub(r"\s+", " ", t)


# ---------------- 抓取 ----------------

def fetch_mee(src, date_lo, date_hi):
    html = http_get(src["url"])
    items, seen = [], set()
    for m in MEE_RE.finditer(html):
        d, _id, title = m.group(1), m.group(2), clean_title(m.group(3))
        item_date = datetime.strptime(d, "%Y%m%d").date()
        if not (date_lo <= item_date <= date_hi):
            continue
        url = f"{src['base']}/{m.group(0).split('href=\"')[1].split('\"')[0][2:]}"
        if url in seen:
            continue
        seen.add(url)
        items.append({"source": src["name"], "tag": src["tag"], "title": title,
                      "url": url, "date": item_date.isoformat()})
    return items


def fetch_e20(src):
    from urllib.parse import urlparse
    html = http_get(src["url"])
    items, seen = [], set()
    for m in E20_RE.finditer(html):
        href, _id, title = m.group(1), m.group(2), clean_title(m.group(3))
        path = urlparse(href).path
        url = src["base"] + path  # 归一化：绝对/相对链接去重
        if url in seen:
            continue
        seen.add(url)
        items.append({"source": src["name"], "tag": src["tag"], "title": title,
                      "url": url, "date": None})
    return items


def fetch_rss(src, date_lo, date_hi):
    xml = http_get(src["url"])
    root = ET.fromstring(xml.encode() if isinstance(xml, str) else xml)
    kws = src.get("keywords", [])
    items = []
    for it in root.iter("item"):
        title_el = it.find("title")
        link_el = it.find("link")
        date_el = it.find("pubDate")
        if title_el is None or link_el is None or not title_el.text:
            continue
        title = clean_title(title_el.text)
        if kws and not any(k in title for k in kws):
            continue
        if date_el is not None and date_el.text:
            try:
                d = parsedate_to_datetime(date_el.text).date()
                if not (date_lo <= d <= date_hi):
                    continue
                item_date = d.isoformat()
            except Exception:  # noqa: BLE001
                item_date = None
        else:
            item_date = None
        items.append({"source": src["name"], "tag": src["tag"], "title": title,
                      "url": (link_el.text or "").strip(), "date": item_date})
    return items


def collect(news_date, allow_undated=True):
    """抓所有源。带日期的源取 news_date±1 天；无日期源仅在当天版使用。"""
    lo = news_date - timedelta(days=1)
    hi = news_date + timedelta(days=1)
    all_items, report = [], []
    for src in SOURCES:
        try:
            if src["type"] == "mee":
                items = fetch_mee(src, lo, hi)
            elif src["type"] == "e20":
                items = fetch_e20(src) if allow_undated else []
            else:
                items = fetch_rss(src, lo, hi)
            all_items.extend(items)
            report.append(f"{src['name']}: {len(items)}条")
        except Exception as e:  # noqa: BLE001
            report.append(f"{src['name']}: 失败({e})")
    before = len(all_items)
    all_items = [it for it in all_items if not LEADER_RE.search(it["title"])]
    log(f"剔除领导活动/会议类{before - len(all_items)}条")
    log("信源抓取 " + " | ".join(report))
    if not all_items:
        raise RuntimeError("所有信源都没有抓到内容，检查网络或把日志发回来调整信源")
    return all_items


def fetch_article(url, max_chars=1400):
    """抓正文前若干字，给LLM当素材。失败返回空串（LLM只用标题写）。"""
    try:
        html = http_get(url, timeout=20, retries=1)
        html = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
        paras = [re.sub(r"\s+", " ", html_mod.unescape(re.sub(r"<[^>]+>", " ", p))).strip()
                 for p in re.findall(r"<p[^>]*>(.*?)</p>", html, flags=re.S | re.I)]
        text = "".join(p for p in paras if len(p) >= 20)
        return text[:max_chars]
    except Exception as e:  # noqa: BLE001
        log(f"正文抓取失败 {url}: {e}")
        return ""


# ---------------- LLM ----------------

def llm(messages, max_tokens=4000, temperature=0.6):
    # 用 or 处理空字符串：未配置的secret会展开为空值
    base = (os.environ.get("LLM_API_BASE") or "https://api.deepseek.com").rstrip("/")
    key = os.environ.get("LLM_API_KEY")
    if not key:
        raise RuntimeError("缺少环境变量 LLM_API_KEY")
    model = os.environ.get("LLM_MODEL") or "deepseek-flash"
    last_err = None
    for attempt in range(3):
        try:
            r = requests.post(f"{base}/chat/completions",
                              json={"model": model, "messages": messages,
                                    "max_tokens": max_tokens, "temperature": temperature},
                              headers={"Authorization": f"Bearer {key}"}, timeout=300)
            r.raise_for_status()
        except Exception as e:  # noqa: BLE001
            last_err = e
            log(f"LLM请求异常(第{attempt + 1}次): {e}")
            time.sleep(3)
            continue
        data = r.json()
        content = data["choices"][0]["message"]["content"] or ""
        if content.strip():
            return content.strip()
        reason = data["choices"][0].get("finish_reason")
        # 思考型模型会把输出配额花在推理上，正文为空：加大配额重试
        last_err = RuntimeError(f"LLM返回空内容(finish_reason={reason}, model={model}, max_tokens={max_tokens})")
        log(f"LLM第{attempt + 1}次空返回(finish_reason={reason})，加大输出配额重试")
        max_tokens = min(max_tokens * 2, 8192)
        time.sleep(2)
    raise last_err


def llm_select(items, want=10):
    """第一步：从标题里选出今天值得说的新闻（JSON数组下标）。失败就取前N条。"""
    lines = "\n".join(f"{i}|{it['source']}|{it['tag']}|{it.get('date') or '近日'}|{it['title']}"
                      for i, it in enumerate(items))
    prompt = (
        "下面是今天抓到的环保相关新闻标题（格式：序号|来源|分类|日期|标题）。"
        f"请为一位环保行业从业者挑选最多{want}条信息增量最大的新闻：重大项目与中标、行业企业动向、"
        "碳与气候、有实质内容的政策与标准优先；领导调研视察类、会议礼仪类、纯政治外事类、纯娱乐类剔除；"
        "重复报道只保留一条。只输出JSON数组（如下 [0,3,5]），不要任何解释。\n\n" + lines
    )
    try:
        out = llm([{"role": "user", "content": prompt}], max_tokens=600, temperature=0.2)
        idx = json.loads(re.search(r"\[[\d,\s]*\]", out).group(0))
        picked = [items[i] for i in idx if 0 <= i < len(items)]
        if picked:
            return picked[:want]
    except Exception as e:  # noqa: BLE001
        log(f"LLM选稿失败，退回按来源优先排序: {e}")
    order = {"政策发布": 0, "AI×环保": 1, "水务行业": 2, "固废行业": 3, "大气行业": 4}
    items_sorted = sorted(items, key=lambda x: order.get(x["tag"], 9))
    return items_sorted[:want]


PREAMBLE = (
    "你是一档私人环保行业电台的主播，听众是环保行业从业者。只输出可以直接朗读的口播正文："
    "不要任何标题、序号、符号标记（无#、*、【】、emoji、链接），不要开场白和自我介绍，直接进入内容。"
    "铁律——禁止一切口水话和套话：不许出现'时间关系''我们慢慢来''慢慢听''话不多说''这个那个'"
    "'接下来我们''让我们一起''咱们先''闲话少叙'等填充语；"
    "条与条之间直接切换，不写过渡句，不预告下一条，不回顾上一条；"
    "每一句话都必须带具体信息（事实、数字、影响），宁可少写几条，也绝不注水凑字数；"
    "素材不够时直接提前收尾。用词平实，句子别太长，念起来顺。涉及数字直接说（如2.78亿元）。"
    "单位和缩写一律用汉字，便于朗读：兆瓦不写MW、吉瓦不写GW、千瓦时不写kWh、百分之三不写3%、细颗粒物不说PM2.5、化学需氧量不说COD；仅AI、IPO、GDP这类大众惯用缩写可保留。"
)


def write_script(selected, edition, news_date):
    """第二步：写成口播稿。睡前版分两段生成，保证篇幅。"""
    st = STYLES[edition]
    lo, hi = st["target_chars"]
    ctx_lines = "\n".join(
        f"- [{it['tag']}|{it.get('date') or '近日'}] {it['title']}（来源:{it['source']}）\n  素材:{it.get('body') or '（仅标题）'}"
        for it in selected)
    date_cn = f"{news_date.month}月{news_date.day}日"

    if edition == "commute":
        prompt = (
            f"{PREAMBLE}\n今天是{date_cn}早间通勤时段。写一期不少于{lo}字的新闻速报（{lo}字是底线不是上限，写足再收，不许提前收尾）："
            "开场一句问候＋今天日期（就一句）；然后逐条播报下面的新闻（每条3-6句：发生了什么+关键数字+对行业/从业者意味着什么，素材里有的细节要讲出来）；"
            "条与条之间直接说下一条，禁止任何过渡句；不要写结尾告别语（新闻讲完即止，结尾和知识栏目由系统统一处理）。"
            "每条新闻的最后一句，给从业者一句具体的'跟你有关'：一个提醒、一个机会或一个风险；相邻两条的开头句式不要雷同。"
            "同样一件事的多个来源只讲一次。\n\n新闻清单：\n" + ctx_lines
        )
        return llm([{"role": "user", "content": prompt}], max_tokens=8000)

    part1_prompt = (
        f"{PREAMBLE}\n今天是{date_cn}晚间的睡前时段，这期节目的作用是让听众边听边放松、渐渐犯困。"
        f"写本期的前半部分，不少于{int(lo * 0.55)}字（这是底线不是上限，写足再收，不许提前收尾）："
        "开场：欢迎收听环保夜话，今晚慢慢聊聊这一天环保行业发生的事，语气平缓（一两句就够）；"
        "然后从下面的新闻里挑政策与重大条目，用平静叙述的方式讲（每条2-4句，语速感要慢：多用逗号和句号，"
        "把长信息拆成短句，不制造紧迫感，避免'重磅''突发'这类词；平缓是指节奏慢，不是啰嗦，禁止车轱辘话和重复）。"
        "写到哪里算哪里，不要总结收尾（后半部分另外生成）。\n\n新闻清单：\n" + ctx_lines
    )
    part1 = llm([{"role": "user", "content": part1_prompt}], max_tokens=8000)
    part2_prompt = (
        f"{PREAMBLE}\n接续睡前栏目后半部分，不少于{int(lo * 0.45)}字（底线不是上限，写足再收），语气与前文一致、平缓催眠（平缓指节奏，不是啰嗦，禁止车轱辘话）。"
        "内容：剩余新闻（行业动态/AI等）逐条平静讲完；然后固定收尾："
        "'今天的环保行业，就聊到这里。该知道的都知道了，剩下的，明天再说也不迟。"
        "现在，把手机放远一点，闭上眼睛，好好休息。晚安。'。\n\n前文最后400字（保持连贯）：\n"
        + part1[-400:] + "\n\n剩余新闻清单：\n" + ctx_lines
    )
    part2 = llm([{"role": "user", "content": part2_prompt}], max_tokens=8000)
    return part1 + "\n\n" + part2


def make_title(selected, edition, news_date):
    try:
        t = llm([{"role": "user", "content":
                  "根据下面新闻标题，写一个不超过20字的节目主题概括，纯文本无标点结尾：\n"
                  + "\n".join(it["title"] for it in selected[:8])}],
                max_tokens=300, temperature=0.4)
        t = t.split("\n")[0].strip().strip('"“”')
        if 4 <= len(t) <= 24:
            return t
    except Exception:  # noqa: BLE001
        pass
    return selected[0]['title'][:14]


def tidy_for_tts(text):
    text = re.sub(r"[#*`>\\]|https?://\S+", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


def load_kb():
    """加载环保知识栏目库：kb/ 目录下每个txt，首行为标题，其余为正文。"""
    out = []
    for f in sorted(KB_DIR.glob("*.txt")) if KB_DIR.exists() else []:
        try:
            text = f.read_text(encoding="utf-8").strip()
            first, _, body = text.partition("\n")
            if first.strip() and body.strip():
                out.append((first.strip(), body.strip()))
        except Exception:  # noqa: BLE001
            pass
    return out


def load_seen(days=6):
    """读最近几天已播过的新闻标题，用于选稿去重。"""
    try:
        data = json.loads((DOCS / "seen.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    today = datetime.now().date()
    return {d: ts for d, ts in data.items()
            if (datetime.fromisoformat(d).date() - today).days >= -days}


def save_seen(news_date, titles):
    """记录本集播过的新闻标题，保留最近6天，文件随仓库提交实现跨日去重。"""
    f = DOCS / "seen.json"
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        data = {}
    today = datetime.now().date()
    data = {d: ts for d, ts in data.items()
            if (datetime.fromisoformat(d).date() - today).days >= -6}
    data[news_date.isoformat()] = titles
    f.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def assemble_commute(news_body, news_date):
    """通勤版拼装：新闻速报 + 知识栏目按日期轮换补足时长 + 固定结尾。"""
    entries = load_kb()
    total = len(news_body)
    target, cap, seg = 5000, 4, []
    # 轮换：以固定起点按"每天3条"推进，30条库十天一轮回，相邻天不重样
    base_ord = datetime(2026, 11, 27).date().toordinal()
    idx0 = ((news_date.toordinal() - base_ord) * cap) % len(entries) if entries else 0
    for i in range(cap):
        if not entries or total >= target:
            break
        title, body = entries[(idx0 + i) % len(entries)]
        lead = "说完新闻，给你讲个行业里的门道。" if i == 0 else "再来一条。"
        seg.append(f"{lead}今天的题目是《{title}》。{body}")
        total += len(body)
    parts = [news_body] + seg
    return "\n\n".join(parts) + "\n\n好了，今天就到这里。以上就是今天的环保资讯，我们明天见。"


# ---------------- TTS ----------------

def split_chunks(text, limit=850):
    paras = [p.strip() for p in text.split("\n") if p.strip()]
    chunks, buf = [], ""
    for p in paras:
        while len(p) > limit:  # 超长段落硬切
            cut = p.rfind("。", 0, limit)
            cut = cut + 1 if cut > 200 else limit
            if buf:
                chunks.append(buf)
                buf = ""
            chunks.append(p[:cut])
            p = p[cut:]
        if len(buf) + len(p) + 2 > limit:
            chunks.append(buf)
            buf = p
        else:
            buf = (buf + "\n" + p) if buf else p
    if buf:
        chunks.append(buf)
    return chunks


def synth(text, style_key, out_path):
    from edge_tts import Communicate
    st = STYLES[style_key]
    chunks = split_chunks(text)
    log(f"TTS：共{len(chunks)}段，音色{st['voice']} 语速{st['rate']}")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".part.mp3")
    data = b""
    for i, ch in enumerate(chunks):
        for attempt in range(3):
            try:
                asyncio.run(Communicate(ch, st["voice"], rate=st["rate"],
                                        pitch=st["pitch"]).save(str(tmp)))
                break
            except Exception as e:  # noqa: BLE001
                if attempt == 2:
                    raise RuntimeError(f"TTS第{i + 1}段失败: {e}") from e
                time.sleep(3)
        data += tmp.read_bytes()
    tmp.unlink(missing_ok=True)
    out_path.write_bytes(data)
    dur = int(len(data) * 8 / 48000)  # edge-tts默认48kbps
    log(f"音频完成 {out_path.name} 大小{len(data) // 1024}KB 约{dur // 60}分{dur % 60}秒")
    return len(data), dur


# ---------------- RSS ----------------

def build_feed():
    SITE = os.environ.get("SITE_BASE", "https://REPLACE-ME.example/envcast").rstrip("/")
    EP_DIR.mkdir(parents=True, exist_ok=True)
    FEED_DIR.mkdir(parents=True, exist_ok=True)
    eps = []
    for jf in sorted(EP_DIR.glob("*.json")):
        try:
            eps.append(json.loads(jf.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001
            pass
    eps.sort(key=lambda x: x.get("pubDate", ""), reverse=True)
    (FEED_DIR / "episodes.json").write_text(
        json.dumps({"site": SITE, "episodes": eps}, ensure_ascii=False, indent=1), encoding="utf-8")

    RFC = "%a, %d %b %Y %H:%M:%S %z"
    items_xml = []
    for e in eps:
        url = f"{SITE}/{e['file']}"
        pub = datetime.fromisoformat(e["pubDate"]).astimezone(timezone.utc).strftime(RFC)
        dur = e.get("duration", 0)
        items_xml.append(f"""    <item>
      <title>{escape(e['title'])}</title>
      <link>{escape(SITE)}</link>
      <guid isPermaLink="false">{escape(e['guid'])}</guid>
      <pubDate>{pub}</pubDate>
      <description>{escape(e.get('description', ''))}</description>
      <enclosure url="{escape(url)}" length="{e.get('size', 0)}" type="audio/mpeg"/>
      <itunes:duration>{dur // 60}:{dur % 60:02d}</itunes:duration>
    </item>""")
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>我的环保电台</title>
    <link>{escape(SITE)}</link>
    <language>zh-cn</language>
    <description>私人订制：每天两集，睡前版慢速催眠，通勤版高密度资讯。内容为公开环保新闻整理。</description>
    <itunes:author>envcast</itunes:author>
    <itunes:explicit>false</itunes:explicit>
    <itunes:image href="{escape(SITE)}/cover.png"/>
{chr(10).join(items_xml)}
  </channel>
</rss>
"""
    (FEED_DIR / "podcast.xml").write_text(xml, encoding="utf-8")
    log(f"RSS重建完成：{len(eps)}集 -> {FEED_DIR / 'podcast.xml'}")


# ---------------- 主流程 ----------------

def run(edition, offset):
    st = STYLES[edition]
    today = datetime.now().date()
    news_date = today - timedelta(days=offset)
    if edition == "commute" and offset == 0:
        news_date -= timedelta(days=1)  # 早7点还没有今天的完整新闻，讲昨天的
    log(f"生成 {st['label']} 新闻日期={news_date}")
    items = collect(news_date, allow_undated=(offset == 0))
    log(f"共{len(items)}条候选")
    seen = set(sum(load_seen().values(), []))
    fresh = [it for it in items if it["title"] not in seen]
    log(f"去重：{len(items)}条候选中剔除最近播过{len(items) - len(fresh)}条")
    if len(fresh) >= 5:
        items = fresh
    selected = llm_select(items, want=16 if edition == "commute" else 10)
    log(f"选定{len(selected)}条：")
    for it in selected:
        log(f"  [{it['tag']}] {it['title']}")
    for it in selected:
        it["body"] = fetch_article(it["url"])
    script = write_script(selected, edition, news_date)
    script = tidy_for_tts(script)
    if edition == "commute":
        # 去掉AI可能自带的结尾，知识栏目和固定结尾由系统统一拼装
        news_body = re.sub(r"以上就是今天的环保资讯[^\n]*", "", script).strip()
        script = assemble_commute(news_body, news_date)
    log(f"文稿{len(script)}字")
    min_chars = 3600 if edition == "commute" else 2800
    if len(script) < min_chars:
        raise RuntimeError(f"成稿仅{len(script)}字（要求不少于{min_chars}字），疑似AI偷懒，本次不发布节目")
    (ROOT / "dev" / f"last_script_{edition}.txt").parent.mkdir(exist_ok=True)
    (ROOT / "dev" / f"last_script_{edition}.txt").write_text(script, encoding="utf-8")

    headline = make_title(selected, edition, news_date)
    title = f"{news_date.month}月{news_date.day}日 {st['label']}·{headline}"
    fname = f"{news_date.isoformat()}-{edition}.mp3"
    out = EP_DIR / fname
    size, dur = synth(script, edition, out)
    # 文字稿存档 + 记录已播标题：方便随时回看审稿、次日选稿去重（都随仓库提交）
    (DOCS / "scripts").mkdir(parents=True, exist_ok=True)
    (DOCS / "scripts" / f"{news_date.isoformat()}-{edition}.txt").write_text(script, encoding="utf-8")
    save_seen(news_date, [it["title"] for it in selected])

    meta = {
        "guid": fname,
        "file": f"episodes/{fname}",
        "title": title,
        "description": f"{st['label']}。素材来源：生态环境部、中国水网、中国固废网、中国大气网等公开报道。",
        "date": news_date.isoformat(),
        "edition": edition,
        "size": size,
        "duration": dur,
        "pubDate": datetime.now(timezone.utc).isoformat(),
    }
    (EP_DIR / f"{news_date.isoformat()}-{edition}.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    build_feed()
    log("完成 ✓")


def selftest():
    ok = True
    lo, hi = datetime.now().date() - timedelta(days=1), datetime.now().date()
    for src in SOURCES:
        try:
            n = {"mee": lambda: len(fetch_mee(src, lo, hi)),
                 "e20": lambda: len(fetch_e20(src)),
                 "rss": lambda: len(fetch_rss(src, lo, hi))}[src["type"]]()
            print(f"  ✓ {src['name']}: {n}条")
            ok = ok and n > 0
        except Exception as e:  # noqa: BLE001
            print(f"  ✗ {src['name']}: {e}")
            ok = False
    try:
        import edge_tts  # noqa: F401
        print("  ✓ edge-tts已安装")
    except ImportError:
        print("  ✗ edge-tts未安装：pip install edge-tts")
        ok = False
    key = os.environ.get("LLM_API_KEY")
    print(f"  {'✓' if key else '✗(run模式必需)'} LLM_API_KEY{'已设置' if key else '未设置'}")
    print("自检" + ("通过" if ok else "有问题"))


def main():
    ap = argparse.ArgumentParser(description="envcast 私人环保电台")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--edition", choices=["sleep", "commute"], default="sleep")
    r.add_argument("--offset", type=int, default=0, help="回补几天前：0=今天 1=昨天…")
    f = sub.add_parser("fetch")
    f.add_argument("--date", default=datetime.now().date().isoformat())
    a = sub.add_parser("audio")
    a.add_argument("--text-file", required=True)
    a.add_argument("--style", choices=["sleep", "commute"], default="sleep")
    a.add_argument("--out", required=True)
    sub.add_parser("feed")
    sub.add_parser("selftest")
    args = ap.parse_args()
    if args.cmd == "run":
        run(args.edition, args.offset)
    elif args.cmd == "fetch":
        d = datetime.strptime(args.date, "%Y-%m-%d").date()
        items = collect(d, allow_undated=True)
        print(f"\n共{len(items)}条：")
        for it in items[:30]:
            print(f"  [{it['tag']}|{it.get('date') or '近日'}] {it['title']}")
    elif args.cmd == "audio":
        text = tidy_for_tts(Path(args.text_file).read_text(encoding="utf-8"))
        synth(text, args.style, Path(args.out))
    elif args.cmd == "feed":
        build_feed()
    elif args.cmd == "selftest":
        selftest()


if __name__ == "__main__":
    main()
