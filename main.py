#!/usr/bin/env python3
"""スーパーのチラシ画像を取得し、Gemini APIで解析してGmailで通知するスクリプト。"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import html
import io
import json
import logging
import os
import re
import shutil
import smtplib
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime
from email.message import EmailMessage
from email.utils import make_msgid
from pathlib import Path
from typing import Any
from urllib.parse import urljoin
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from google import genai
from google.genai import types
from PIL import Image
from playwright.sync_api import (
    BrowserContext,
    Frame,
    Page,
    Response,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

# --- 定数 ---
JST = ZoneInfo("Asia/Tokyo")
WEEKDAYS_JA = ["月", "火", "水", "木", "金", "土", "日"]
GEMINI_MODEL = "gemini-3.5-flash-lite"
GEMINI_FALLBACK_MODEL = "gemini-3.5-flash"
GMAIL_SMTP_HOST = "smtp.gmail.com"
GMAIL_SMTP_PORT = 465
STORE_SLEEP_SECONDS = 6
MAX_IMAGES_PER_STORE = 4
MIN_IMAGE_WIDTH = 500
MIN_IMAGE_HEIGHT = 400
MIN_IMAGE_BYTES = 35_000
MAX_IMAGE_SIDE = 3072
MAX_EMAIL_ATTACHMENT_BYTES = 16_000_000

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("flyer-notifier")


@dataclass
class FlyerImage:
    """取得したチラシ画像データ。"""

    data: bytes
    mime_type: str
    source: str
    width: int
    height: int


@dataclass
class FlyerItem:
    """Gmailのカテゴリ横断比較に載せる重要な特売品1件。"""

    category: str
    name: str
    price: str
    today_only: bool = False
    note: str = ""


@dataclass
class DetailedFlyerItem:
    """LINE Bot検索用に網羅抽出したチラシ商品1件。"""

    name: str
    price: str
    unit: str = ""
    target_date: str = ""
    note: str = ""
    category: str = ""


@dataclass
class StoreResult:
    """1店舗分のチラシ取得・解析結果。"""

    name: str
    store_type: str
    url: str
    period: str
    highlight: str
    items: list[FlyerItem]
    all_items: list[DetailedFlyerItem]
    images: list[FlyerImage]
    error: str = ""


CATEGORY_ORDER: list[tuple[str, str]] = [
    ("肉", "🥩 肉"),
    ("魚", "🐟 魚"),
    ("野菜・果物", "🥬 野菜・果物"),
    ("日配・食品", "🥚 卵・日配・定番食品"),
]

STORE_STYLE_MAP: dict[str, tuple[str, str, str]] = {
    "inageya": ("いなげや", "#1b8a3e", "🟢"),
    "aeon": ("イオン", "#8b1c74", "🟣"),
    "yaoko": ("ヤオコー", "#d93025", "🔴"),
    "seki": ("セキ薬品", "#e67e22", "🟠"),
    "aoki": ("アオキ", "#00897b", "🩵"),
    "itoyokado": ("ヨーカドー", "#1565c0", "🔵"),
}


def get_store_badge(store_type: str, store_name: str) -> tuple[str, str, str]:
    """店舗の短縮名・カラーコード・絵文字を返す。"""
    if store_type in STORE_STYLE_MAP:
        return STORE_STYLE_MAP[store_type]
    short = store_name.split()[0][:6]
    return (short, "#455a64", "🔵")


def sanitize_filename(name: str) -> str:
    """ファイルパスに使える安全なディレクトリ名に変換する。"""
    cleaned = re.sub(r'[\\/:*?"<>|\s]+', "_", name).strip("_")
    return cleaned or "store"


def normalize_image(raw_bytes: bytes, source: str) -> FlyerImage | None:
    """画像を検証し、大きすぎる場合はリサイズしてJPEG/PNGバイト列に正規化する。"""
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            width, height = img.size
            if width < MIN_IMAGE_WIDTH or height < MIN_IMAGE_HEIGHT:
                return None

            # 極端に細長いバナー画像を除外
            aspect = max(width, height) / max(1, min(width, height))
            if aspect > 4.5:
                return None

            # 大きすぎる場合はアスペクト比を維持して縮小
            if max(width, height) > MAX_IMAGE_SIDE:
                img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE), Image.Resampling.LANCZOS)
                width, height = img.size

            out = io.BytesIO()
            if img.mode in ("RGBA", "LA", "P"):
                img = img.convert("RGB")
            img.save(out, format="JPEG", quality=90, optimize=True)
            return FlyerImage(
                data=out.getvalue(),
                mime_type="image/jpeg",
                source=source,
                width=width,
                height=height,
            )
    except Exception:
        return None


def dedupe_images(images: list[FlyerImage], limit: int = MAX_IMAGES_PER_STORE) -> list[FlyerImage]:
    """内容のハッシュで重複画像を除去し、解像度が高い順に最大limit枚返す。"""
    seen: set[str] = set()
    unique: list[FlyerImage] = []
    for img in sorted(images, key=lambda x: x.width * x.height, reverse=True):
        digest = hashlib.sha256(img.data).hexdigest()
        if digest in seen:
            continue
        seen.add(digest)
        unique.append(img)
        if len(unique) >= limit:
            break
    return unique


class NetworkImageCollector:
    """Playwrightのネットワークレスポンスから高解像度チラシ画像を自動収集する。"""

    def __init__(self) -> None:
        self.candidates: list[tuple[str, bytes]] = []
        self._seen_urls: set[str] = set()

    def attach(self, page: Page) -> None:
        page.on("response", self._on_response)

    def clear(self) -> None:
        self.candidates.clear()
        self._seen_urls.clear()

    def _on_response(self, response: Response) -> None:
        try:
            url = response.url
            if url in self._seen_urls or response.status != 200:
                return
            content_type = response.headers.get("content-type", "").lower()
            if not any(t in content_type for t in ("image/jpeg", "image/png", "image/webp")):
                return
            # アイコンやトラッキング画像を除外
            lower_url = url.lower()
            if any(skip in lower_url for skip in ("favicon", "logo", "icon", "sprite", "banner_ad")):
                return
            body = response.body()
            if len(body) < MIN_IMAGE_BYTES:
                return
            self._seen_urls.add(url)
            self.candidates.append((url, body))
        except Exception:
            # リダイレクトや破棄済みレスポンスは無視
            pass

    def to_flyer_images(self) -> list[FlyerImage]:
        results: list[FlyerImage] = []
        for url, body in self.candidates:
            normalized = normalize_image(body, source=f"network:{url}")
            if normalized:
                results.append(normalized)
        return results


def _score_flyer_url(url: str) -> int:
    """URLがチラシ本体画像らしいかを簡易スコアリングする。"""
    lower = url.lower()
    score = 0
    for kw in ("flyer", "chirashi", "shufoo", "tokubai", "leaf", "orikomi", "pdf", "page"):
        if kw in lower:
            score += 10
    for bad in ("logo", "icon", "header", "footer", "nav", "btn", "button", "sns"):
        if bad in lower:
            score -= 15
    return score


def _collect_dom_images_from_frame(page: Page, frame: Frame) -> list[FlyerImage]:
    """指定フレーム内の高解像度 <img> 要素からチラシ画像をダウンロードする。"""
    results: list[FlyerImage] = []
    try:
        img_infos: list[dict[str, Any]] = frame.evaluate(
            """() => {
                return Array.from(document.querySelectorAll('img')).map(img => ({
                    src: img.currentSrc || img.src || '',
                    alt: img.alt || '',
                    naturalWidth: img.naturalWidth || 0,
                    naturalHeight: img.naturalHeight || 0,
                    rectWidth: Math.round(img.getBoundingClientRect().width || 0),
                    rectHeight: Math.round(img.getBoundingClientRect().height || 0),
                })).filter(i => i.src && !i.src.startsWith('data:image/svg'));
            }"""
        )
    except Exception:
        return results

    # チラシらしさと解像度でソート
    img_infos.sort(
        key=lambda i: (
            _score_flyer_url(i["src"] + " " + i["alt"]),
            i["naturalWidth"] * i["naturalHeight"],
        ),
        reverse=True,
    )

    frame_url = frame.url or page.url
    for info in img_infos[:12]:
        if info["naturalWidth"] < MIN_IMAGE_WIDTH and info["rectWidth"] < MIN_IMAGE_WIDTH:
            continue
        src = urljoin(frame_url, info["src"])
        try:
            resp = page.request.get(src, timeout=15000)
            if resp.ok:
                raw = resp.body()
                if len(raw) >= MIN_IMAGE_BYTES:
                    normalized = normalize_image(raw, source=f"img:{src}")
                    if normalized:
                        results.append(normalized)
        except Exception:
            continue
    return results


def _collect_canvas_images_from_frame(frame: Frame) -> list[FlyerImage]:
    """指定フレーム内の大きな <canvas> 要素（デジタルチラシビューア等）をキャプチャする。"""
    results: list[FlyerImage] = []
    try:
        canvases = frame.locator("canvas")
        count = canvases.count()
        for idx in range(min(count, 6)):
            canvas = canvases.nth(idx)
            box = canvas.bounding_box()
            if not box or box["width"] < 400 or box["height"] < 350:
                continue
            raw = canvas.screenshot(type="png", timeout=15000)
            normalized = normalize_image(raw, source=f"canvas:{frame.url}#{idx}")
            if normalized:
                results.append(normalized)
    except Exception:
        pass
    return results


def _wait_for_page_settle(page: Page, wait_ms: int = 3000) -> None:
    """動的コンテンツや遅延読み込み画像が描画されるのを待つ。"""
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except PlaywrightTimeoutError:
        pass
    page.wait_for_timeout(wait_ms)


def _try_click_flyer_entry(
    context: BrowserContext,
    page: Page,
    selectors: list[str],
    collector: NetworkImageCollector,
) -> Page:
    """
    チラシサムネイルや「チラシを見る」リンクをクリックする。
    別タブで開いた場合は新しいPageを返し、同一タブ遷移なら元のPageを返す。
    """
    for selector in selectors:
        try:
            locator = page.locator(selector).first
            if locator.count() == 0 or not locator.is_visible(timeout=2000):
                continue

            logger.info("  チラシリンクをクリック: %s", selector)
            collector.clear()
            before_pages = list(context.pages)
            try:
                with context.expect_page(timeout=5000) as new_page_info:
                    locator.click(timeout=5000)
                new_page = new_page_info.value
                collector.attach(new_page)
                _wait_for_page_settle(new_page, wait_ms=4000)
                return new_page
            except PlaywrightTimeoutError:
                # 同一タブで遷移またはモーダル展開された場合
                if len(context.pages) > len(before_pages):
                    new_page = context.pages[-1]
                    collector.attach(new_page)
                    _wait_for_page_settle(new_page, wait_ms=4000)
                    return new_page
                _wait_for_page_settle(page, wait_ms=3500)
                return page
        except Exception:
            continue
    return page


def _try_capture_back_side(page: Page, collector: NetworkImageCollector) -> list[FlyerImage]:
    """デジタルチラシに「裏面」「次のページ」ボタンがあれば切り替えて追加キャプチャする。"""
    extra: list[FlyerImage] = []
    back_selectors = [
        "button:has-text('裏面')",
        "a:has-text('裏面')",
        "button:has-text('うら')",
        "a:has-text('うら')",
        "[aria-label*='次']",
        "button:has-text('次へ')",
    ]
    for frame in [page.main_frame, *page.frames]:
        for sel in back_selectors:
            try:
                loc = frame.locator(sel).first
                if loc.count() > 0 and loc.is_visible(timeout=1000):
                    logger.info("  裏面/次ページへ切り替え: %s", sel)
                    loc.click(timeout=3000)
                    page.wait_for_timeout(2500)
                    extra.extend(_collect_canvas_images_from_frame(frame))
                    extra.extend(_collect_dom_images_from_frame(page, frame))
                    return extra
            except Exception:
                continue
    return extra


def _date_range_includes_today(text: str, today_jst: datetime) -> bool:
    """テキスト内の 'M/D～M/D' 形式の期間に本日が含まれるかを判定する。"""
    pattern = r"(\d{1,2})/(\d{1,2})(?:[（(][^）)]+[）)])?\s*[～〜~\-－]\s*(\d{1,2})/(\d{1,2})"
    today_d = today_jst.date()
    for m in re.finditer(pattern, text):
        sm, sd, em, ed = (int(m.group(i)) for i in range(1, 5))
        try:
            start_d = date(today_d.year, sm, sd)
            end_year = today_d.year + (1 if (em, ed) < (sm, sd) else 0)
            end_d = date(end_year, em, ed)
            # 年またぎで現在が1月のケース（例: 12/29～1/3 を 1/2 に見る場合）
            if today_d < start_d and (em, ed) < (sm, sd):
                start_d = date(today_d.year - 1, sm, sd)
                end_d = date(today_d.year, em, ed)
            if start_d <= today_d <= end_d:
                return True
        except ValueError:
            continue
    return False


def _download_bytes(url: str, timeout: int = 15) -> bytes | None:
    """単純なGETリクエストでバイナリを取得する。"""
    try:
        req = Request(url, headers={"User-Agent": USER_AGENT})
        with urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                return resp.read()
    except Exception:
        return None
    return None


def _stitch_spangle_page(
    tile_jobs: list[tuple[int, int, str]],
    canvas_w: int,
    canvas_h: int,
    tile_w: int,
    tile_h: int,
    source: str,
) -> FlyerImage | None:
    """Spangle（chirashiplus）のタイル画像を結合して1枚のFlyerImageを生成する。"""
    def fetch(job: tuple[int, int, str]) -> tuple[int, int, bytes | None]:
        row, col, url = job
        return row, col, _download_bytes(url)

    canvas = Image.new("RGB", (canvas_w, canvas_h), (255, 255, 255))
    loaded = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        for row, col, raw in pool.map(fetch, tile_jobs):
            if not raw:
                continue
            try:
                with Image.open(io.BytesIO(raw)) as tile_img:
                    canvas.paste(tile_img.convert("RGB"), (col * tile_w, row * tile_h))
                    loaded += 1
            except Exception:
                continue

    if loaded == 0:
        return None

    out = io.BytesIO()
    canvas.save(out, format="JPEG", quality=92, optimize=True)
    return normalize_image(out.getvalue(), source=source)


def _extract_inageya_flyers(
    context: BrowserContext,
    page: Page,
    today_jst: datetime,
) -> list[FlyerImage]:
    """いなげや店舗ページから本日有効なチラシを開き、Spangleタイルを結合して高解像度画像を取得する。"""
    items: list[dict[str, Any]] = page.evaluate(
        """() => {
            return Array.from(document.querySelectorAll('a')).filter(a => {
                const img = a.querySelector('img');
                return img && (img.src || '').includes('cips.chirashiplus.tv');
            }).map((a, idx) => {
                const box = a.closest('li, div, td') || a.parentElement;
                const parent = box && box.parentElement ? box.parentElement : box;
                return {
                    idx,
                    text: (box ? box.innerText : '').trim().replace(/\\s+/g, ' '),
                    parentText: (parent ? parent.innerText : '').trim().replace(/\\s+/g, ' '),
                };
            });
        }"""
    )
    if not items:
        return []

    def score_item(it: dict[str, Any]) -> tuple[int, int]:
        txt = f"{it['text']} {it['parentText']}"
        score = 0
        if "スマホ版" in txt:
            score -= 200
        if _date_range_includes_today(txt, today_jst):
            score += 100
        if "号" in it["text"]:
            score += 30
        if any(bad in txt for bad in ("キャンペーン", "ドキップライス", "おせち", "予約", "ギフト")):
            score -= 40
        return (score, -it["idx"])

    ranked = sorted(items, key=score_item, reverse=True)
    chosen = ranked[0]
    logger.info("  いなげや対象チラシを選択: %s", chosen["text"])

    loc = page.locator("a:has(img[src*='cips.chirashiplus.tv'])").nth(chosen["idx"])
    viewer_page: Page | None = None
    try:
        with context.expect_page(timeout=8000) as new_page_info:
            loc.click(timeout=5000)
        viewer_page = new_page_info.value
        _wait_for_page_settle(viewer_page, wait_ms=3000)
    except Exception as exc:
        logger.warning("  いなげやビューア遷移に失敗しました: %s", exc)
        return []

    spangle_data: dict[str, Any] | None = viewer_page.evaluate(
        """() => {
            const o = window.__SpangleOptions__;
            if (!o || !Array.isArray(o.sizes) || typeof o.tileUrl !== 'function') return null;
            const sizes = o.sizes;
            // 最大辺が2200px以下で最も高解像度なレベルを選択（該当なしなら最小レベル）
            let level = 0;
            for (let i = 0; i < sizes.length; i++) {
                if (Math.max(sizes[i].width, sizes[i].height) <= 2200) {
                    level = i;
                }
            }
            const sz = sizes[level];
            const pages = Math.min(o.pages || 1, 4);
            const tileW = (o.tileSize && o.tileSize.width) || 250;
            const tileH = (o.tileSize && o.tileSize.height) || 250;
            const pageTiles = [];
            for (let p = 0; p < pages; p++) {
                const jobs = [];
                for (let r = 0; r < sz.row; r++) {
                    for (let c = 0; c < sz.col; c++) {
                        jobs.push([r, c, o.tileUrl(p, level, r, c)]);
                    }
                }
                pageTiles.push(jobs);
            }
            return {
                width: sz.width,
                height: sz.height,
                tileW,
                tileH,
                level,
                pageTiles,
            };
        }"""
    )

    if not spangle_data:
        return []

    results: list[FlyerImage] = []
    for p_idx, jobs in enumerate(spangle_data["pageTiles"][:MAX_IMAGES_PER_STORE]):
        logger.info(
            "  いなげやチラシ ページ%d/%d をタイル結合中 (%dx%d, %dタイル)...",
            p_idx + 1,
            len(spangle_data["pageTiles"]),
            spangle_data["width"],
            spangle_data["height"],
            len(jobs),
        )
        img = _stitch_spangle_page(
            tile_jobs=[(r, c, u) for r, c, u in jobs],
            canvas_w=spangle_data["width"],
            canvas_h=spangle_data["height"],
            tile_w=spangle_data["tileW"],
            tile_h=spangle_data["tileH"],
            source=f"spangle:{viewer_page.url}#p{p_idx}",
        )
        if img:
            results.append(img)
    return results


def _extract_aeon_flyers(
    context: BrowserContext,
    page: Page,
    today_jst: datetime,
) -> list[FlyerImage]:
    """イオンスタイル店舗ページ内のaeonsquare iframeから高解像度チラシ画像を取得する。"""
    viewer_url: str | None = None
    for frame in page.frames:
        if "aeonsquare" not in frame.url and "chirashi" not in frame.url:
            continue
        try:
            href = frame.evaluate(
                """() => {
                    const a = document.querySelector("a.info-link[href*='viewer'], a[href*='aeonsquare.net/viewer']");
                    return a ? a.href : null;
                }"""
            )
            if href:
                viewer_url = href
                break
        except Exception:
            continue

    if not viewer_url:
        return []

    logger.info("  イオンチラシビューアを開いてJSON情報を取得中: %s", viewer_url)
    viewer_page = context.new_page()
    flier_json: dict[str, Any] = {}

    def on_response(resp: Response) -> None:
        if flier_json:
            return
        if "viewer/json/" in resp.url and resp.url.endswith(".json") and resp.status == 200:
            try:
                data = resp.json()
                if isinstance(data, dict) and "fliers" in data:
                    flier_json.update(data)
            except Exception:
                pass

    viewer_page.on("response", on_response)
    viewer_page.goto(viewer_url, wait_until="domcontentloaded", timeout=45000)
    _wait_for_page_settle(viewer_page, wait_ms=2500)

    fliers_dict = flier_json.get("fliers")
    if not isinstance(fliers_dict, dict) or not fliers_dict:
        return []

    now_naive = today_jst.replace(tzinfo=None)
    active_fliers: list[dict[str, Any]] = []
    for entry in fliers_dict.values():
        if not isinstance(entry, dict) or not entry.get("images"):
            continue
        start_str = str(entry.get("start", ""))
        end_str = str(entry.get("end", ""))
        try:
            start_dt = datetime.strptime(start_str, "%Y-%m-%d %H:%M:%S")
            end_dt = datetime.strptime(end_str, "%Y-%m-%d %H:%M:%S")
            if not (start_dt <= now_naive <= end_dt):
                continue
            duration_days = (end_dt - start_dt).total_seconds() / 86400.0
        except ValueError:
            duration_days = 30.0
        active_fliers.append({**entry, "_duration_days": duration_days})

    if not active_fliers:
        active_fliers = [
            {**e, "_duration_days": 30.0}
            for e in fliers_dict.values()
            if isinstance(e, dict) and e.get("images")
        ]

    def score_aeon_flier(entry: dict[str, Any]) -> tuple[int, float]:
        title = str(entry.get("title", ""))
        score = 0
        if re.search(r"\d{1,2}/\d{1,2}", title):
            score += 100
        if any(bad in title for bad in ("ご予約", "おせち", "オンライン", "定期便", "味覚便", "コフレ", "ギフト")):
            score -= 80
        if "夜市" in title:
            score -= 20
        # 期間が短い（週末・日替わり等の直近メインチラシ）ほど優先
        return (score, -float(entry.get("_duration_days", 30.0)))

    active_fliers.sort(key=score_aeon_flier, reverse=True)

    results: list[FlyerImage] = []
    seen_imgs: set[str] = set()
    for entry in active_fliers:
        if len(results) >= MAX_IMAGES_PER_STORE:
            break
        title = str(entry.get("title", ""))
        img_names = entry.get("images") or []
        logger.info("  イオン対象チラシ: %s (%d枚)", title, len(img_names))
        for img_name in img_names:
            if len(results) >= MAX_IMAGES_PER_STORE:
                break
            if img_name in seen_imgs:
                continue
            seen_imgs.add(img_name)
            img_url = f"https://chirashi.otoku.aeonsquare.net/viewer/images/{img_name}"
            try:
                resp = viewer_page.request.get(img_url, timeout=20000)
                if resp.ok:
                    raw = resp.body()
                    normalized = normalize_image(raw, source=f"aeon:{img_url}")
                    if normalized:
                        results.append(normalized)
            except Exception:
                continue
        # メインの日付付きチラシが2枚以上取れたら他の長期カタログは混ぜない
        if len(results) >= 2 and re.search(r"\d{1,2}/\d{1,2}", title):
            break

    return results


def _extract_seki_flyers(page: Page) -> list[FlyerImage]:
    """セキ薬品公式チラシページ（/bill）から高解像度チラシ画像（表・裏）を取得する。"""
    urls: list[str] = page.evaluate(
        """() => {
            return Array.from(document.querySelectorAll("img[src*='/uploads/bill_images/']"))
                .map(i => i.currentSrc || i.src || '')
                .filter(Boolean);
        }"""
    )
    results: list[FlyerImage] = []
    for img_url in urls[:MAX_IMAGES_PER_STORE]:
        try:
            resp = page.request.get(img_url, timeout=20000)
            if resp.ok:
                normalized = normalize_image(resp.body(), source=f"seki:{img_url}")
                if normalized:
                    results.append(normalized)
        except Exception:
            continue
    return results


def _extract_aoki_flyers(
    context: BrowserContext,
    page: Page,
    collector: NetworkImageCollector,
) -> tuple[list[FlyerImage], bool]:
    """クスリのアオキ店舗ページからチラシを取得する。掲載なし時は ( [], True ) を返す。"""
    try:
        body_text = page.inner_text("body")
    except Exception:
        body_text = ""

    if "本日チラシの掲載はございません" in body_text or "チラシの掲載はございません" in body_text:
        logger.info("  クスリのアオキ: 本日チラシ掲載なしのためスキップします。")
        return [], True

    # チラシ掲載がある場合はチラシリンクまたはチラシ本体画像を取得
    selectors = [
        "a[href*='shufoo']",
        "a[href*='flyer']",
        "a[href*='chirashi']",
        "a:has-text('チラシ')",
        "img[alt*='チラシ']",
    ]
    target_page = _try_click_flyer_entry(context, page, selectors, collector)
    candidates: list[FlyerImage] = []
    for frame in target_page.frames:
        candidates.extend(_collect_dom_images_from_frame(target_page, frame))
        candidates.extend(_collect_canvas_images_from_frame(frame))
    candidates.extend(collector.to_flyer_images())

    # 店舗マップや定型バナー画像を除外
    filtered = [
        img for img in candidates
        if not any(
            skip in img.source.lower()
            for skip in ("google_map", "icatch", "button_", "caution_", "logo_")
        )
    ]
    return dedupe_images(filtered, limit=MAX_IMAGES_PER_STORE), False


def _extract_itoyokado_flyers(page: Page) -> list[FlyerImage]:
    """イトーヨーカドー（hatobase）デジタルチラシから表・裏の高解像度画像を取得する。"""
    results: list[FlyerImage] = []
    seen_urls: set[str] = set()

    def collect_current() -> None:
        urls: list[str] = page.evaluate(
            """() => {
                return Array.from(document.querySelectorAll("img[src*='content.hatobase.jp/flyer_details/']"))
                    .map(i => i.currentSrc || i.src || '')
                    .filter(Boolean);
            }"""
        )
        for u in urls:
            if u in seen_urls or len(results) >= MAX_IMAGES_PER_STORE:
                continue
            seen_urls.add(u)
            try:
                resp = page.request.get(u, timeout=25000)
                if resp.ok:
                    normalized = normalize_image(resp.body(), source=f"itoyokado:{u}")
                    if normalized:
                        results.append(normalized)
            except Exception:
                continue

    collect_current()

    # 「裏面を見る」があればクリックして裏面も取得
    for sel in ("button:has-text('裏面を見る')", "a:has-text('裏面を見る')", "button:has-text('裏面')", "a:has-text('裏面')"):
        try:
            loc = page.locator(sel).first
            if loc.count() > 0 and loc.is_visible(timeout=1500):
                logger.info("  イトーヨーカドー裏面へ切り替え: %s", sel)
                loc.click(timeout=5000)
                _wait_for_page_settle(page, wait_ms=2500)
                collect_current()
                break
        except Exception:
            continue

    return results


def extract_flyer_images(
    context: BrowserContext,
    store: dict[str, Any],
    today_jst: datetime,
) -> list[FlyerImage]:
    """店舗タイプに応じてページを開き、最新チラシ画像を取得する。"""
    store_type = store.get("type", "generic").lower()
    url = store["url"]
    collector = NetworkImageCollector()

    page = context.new_page()
    collector.attach(page)
    target_page = page

    try:
        logger.info("  ページ読み込み中: %s", url)
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        _wait_for_page_settle(page, wait_ms=3000)

        # 店舗タイプ別の専用取得ロジック
        if store_type == "inageya":
            inageya_imgs = _extract_inageya_flyers(context, page, today_jst)
            if inageya_imgs:
                return dedupe_images(inageya_imgs, limit=MAX_IMAGES_PER_STORE)
            selectors = [
                "a[href*='shufoo']",
                "a[href*='chirashi']",
                "a[href*='flyer']",
                "a:has-text('チラシ')",
                "img[alt*='チラシ']",
            ]
            target_page = _try_click_flyer_entry(context, page, selectors, collector)

        elif store_type == "aeon":
            aeon_imgs = _extract_aeon_flyers(context, page, today_jst)
            if aeon_imgs:
                return dedupe_images(aeon_imgs, limit=MAX_IMAGES_PER_STORE)
            selectors = [
                "a[href*='chirashi']",
                "a[href*='aeonsquare']",
                "a[href*='shufoo']",
                "a:has-text('チラシを見る')",
                "a:has-text('デジタルチラシ')",
                ".flyer a",
                "img[alt*='チラシ']",
            ]
            target_page = _try_click_flyer_entry(context, page, selectors, collector)

        elif store_type == "seki":
            seki_imgs = _extract_seki_flyers(page)
            if seki_imgs:
                return dedupe_images(seki_imgs, limit=MAX_IMAGES_PER_STORE)
            return []

        elif store_type == "aoki":
            aoki_imgs, no_flyer = _extract_aoki_flyers(context, page, collector)
            if no_flyer:
                return []
            return aoki_imgs

        elif store_type == "itoyokado":
            iy_imgs = _extract_itoyokado_flyers(page)
            if iy_imgs:
                return dedupe_images(iy_imgs, limit=MAX_IMAGES_PER_STORE)
            return []

        elif store_type == "yaoko":
            selectors = [
                "a[href*='shufoo']",
                "a[href*='tokubai']",
                "a[href*='chirashi']",
                "a[href*='flyer']",
                "a:has-text('チラシを見る')",
                "a:has-text('チラシ')",
                "img[alt*='チラシ']",
            ]
            target_page = _try_click_flyer_entry(context, page, selectors, collector)

        else:
            # 汎用フォールバック（stores.jsonに新規追加した店舗向け）
            selectors = [
                "a[href*='shufoo']",
                "a[href*='tokubai']",
                "a[href*='chirashi']",
                "a[href*='flyer']",
                "a:has-text('チラシ')",
                "img[alt*='チラシ']",
            ]
            target_page = _try_click_flyer_entry(context, page, selectors, collector)

        # 全フレーム（iframe含む）から画像・canvasを収集
        collected: list[FlyerImage] = []
        for frame in target_page.frames:
            collected.extend(_collect_dom_images_from_frame(target_page, frame))
            collected.extend(_collect_canvas_images_from_frame(frame))

        # 裏面・次ページがあれば追加取得
        collected.extend(_try_capture_back_side(target_page, collector))

        # ネットワーク経由で捕捉した画像も合流
        collected.extend(collector.to_flyer_images())

        # 画像URLスコアが高いものを優先して重複除去
        deduped = dedupe_images(collected, limit=MAX_IMAGES_PER_STORE)

        # どうしても画像が取れない場合はページ全体のスクリーンショットを代替使用
        if not deduped:
            logger.warning("  高解像度チラシ画像を直接検出できなかったため、スクリーンショットで代替します。")
            raw_ss = target_page.screenshot(full_page=True, type="png")
            ss_img = normalize_image(raw_ss, source=f"screenshot:{target_page.url}")
            if ss_img:
                deduped = [ss_img]

        return deduped
    finally:
        for p in list(context.pages):
            try:
                p.close()
            except Exception:
                pass


def save_debug_images(
    images: list[FlyerImage],
    store_name: str,
    today_jst: datetime,
    base_dir: Path,
) -> Path:
    """デバッグ用に取得した画像をローカル保存する。"""
    out_dir = base_dir / "debug_images" / today_jst.strftime("%Y%m%d") / sanitize_filename(store_name)
    out_dir.mkdir(parents=True, exist_ok=True)
    for old_file in out_dir.glob("flyer_*.jpg"):
        old_file.unlink(missing_ok=True)
    for idx, img in enumerate(images, start=1):
        out_path = out_dir / f"flyer_{idx}.jpg"
        out_path.write_bytes(img.data)
    return out_dir


def build_prompt(store_name: str, today_jst: datetime) -> str:
    """Gemini APIに送信する構造化JSON出力プロンプトを生成する。"""
    weekday = WEEKDAYS_JA[today_jst.weekday()]
    date_str = f"{today_jst.year}年{today_jst.month}月{today_jst.day}日（{weekday}）"
    return f"""あなたは日本のスーパーマーケットのチラシを読み取る優秀な買い物アシスタントです。
本日は {date_str}（日本時間）です。

添付された「{store_name}」のチラシ画像を読み取り、Gmail要約用データとLINE検索用の網羅データを以下のJSON形式のみで出力してください。

{{
  "period": "11/25(水)〜11/27(金)",
  "highlight": "鶏もも108円・豚もつ99円・たまご259円",
  "items": [
    {{
      "category": "肉",
      "name": "国産若鶏もも(100g)",
      "price": "108円",
      "today_only": true,
      "note": ""
    }}
  ],
  "all_items": [
    {{
      "category": "肉",
      "name": "国産若鶏もも",
      "price": "108円(税込116.64円)",
      "unit": "100g当り",
      "target_date": "11/27(金)限り",
      "note": ""
    }}
  ]
}}

### 厳守ルール
1. period: チラシの売り出し期間を短く記載（例: "11/27(金)〜11/30(月)"、不明なら "不明"）。
2. highlight: 本日（{today_jst.month}/{today_jst.day}({weekday})）の目玉品トップ3を「商品名+本体価格」で「・」区切り1行（45文字以内）に要約。チラシが読み取れない場合は "チラシ情報を読み取れませんでした" とし、items と all_items は空配列 [] にする。
3. items（Gmail要約用）: チラシ全体から **特に安くて重要な品だけを5〜6品に厳選**（最大6品）。
   - 本日限定（{today_jst.month}/{today_jst.day} 日替わり・朝市・タイムセール）を最優先し、today_only を true にする。
   - category は必ず "肉", "魚", "野菜・果物", "日配・食品" のいずれか。
   - name は18文字以内の簡潔表記、price は本体価格を簡潔に記載（例: "108円", "55円(2袋99円)"）、note は重要条件のみ6文字以内（なければ ""）。
4. all_items（LINE Bot検索用）: チラシ画像から読み取れる **主要な特売商品をできるだけ網羅的に抽出** する（最大80品程度）。
   - 各要素は category（"肉", "魚", "野菜・果物", "日配・食品"）, name（商品名）, price（本体価格・分かれば税込も併記）, unit（"100g当り", "1袋", "1パック"等）, target_date（"11/27(金)限り", "11/25〜11/27", "期間中"等）, note（"お1人様1点限り", "朝市"等、なければ ""）を含める。
5. 推測で商品を作らず、画像から確実に読み取れる情報のみ記載すること。
"""


def _normalize_category(raw_cat: str) -> str:
    """Gemini出力のカテゴリ名を4つの標準カテゴリに正規化する。"""
    c = raw_cat.strip()
    if "肉" in c:
        return "肉"
    if "魚" in c or "鮮魚" in c or "海" in c:
        return "魚"
    if "野菜" in c or "果物" in c or "青果" in c:
        return "野菜・果物"
    return "日配・食品"


def _parse_gemini_json(
    text: str,
) -> tuple[str, str, list[FlyerItem], list[DetailedFlyerItem]]:
    """GeminiのJSONレスポンスを (period, highlight, items, all_items) に変換する。"""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)

    try:
        data = json.loads(cleaned)
        if not isinstance(data, dict):
            raise ValueError("JSON root is not object")
        period = str(data.get("period") or "不明").strip()
        highlight = str(data.get("highlight") or "目玉品情報なし").strip()

        items: list[FlyerItem] = []
        for raw in (data.get("items") or [])[:6]:
            if not isinstance(raw, dict):
                continue
            name = str(raw.get("name") or "").strip()
            price = str(raw.get("price") or "").strip()
            if not name or not price:
                continue
            items.append(
                FlyerItem(
                    category=_normalize_category(str(raw.get("category") or "")),
                    name=name,
                    price=price,
                    today_only=bool(raw.get("today_only", False)),
                    note=str(raw.get("note") or "").strip(),
                )
            )

        all_items: list[DetailedFlyerItem] = []
        for raw in (data.get("all_items") or [])[:120]:
            if not isinstance(raw, dict):
                continue
            name = str(raw.get("name") or "").strip()
            price = str(raw.get("price") or "").strip()
            if not name or not price:
                continue
            all_items.append(
                DetailedFlyerItem(
                    name=name,
                    price=price,
                    unit=str(raw.get("unit") or "").strip(),
                    target_date=str(raw.get("target_date") or period).strip(),
                    note=str(raw.get("note") or "").strip(),
                    category=_normalize_category(str(raw.get("category") or "")),
                )
            )

        # 万一 all_items が空でも items が取れていれば補完する
        if not all_items and items:
            for it in items:
                all_items.append(
                    DetailedFlyerItem(
                        name=it.name,
                        price=it.price,
                        unit="",
                        target_date="本日限り" if it.today_only else period,
                        note=it.note,
                        category=it.category,
                    )
                )

        return period, highlight, items, all_items
    except Exception as exc:
        logger.warning("  Gemini出力のJSON解析にフォールバックします: %s", exc)
        first_line = cleaned.splitlines()[0][:60] if cleaned else "解析結果が空でした。"
        return "不明", first_line, [], []


def _is_retryable_gemini_error(exc: Exception) -> bool:
    """Gemini APIの一時的なレート制限・混雑（429/503/500等）かどうかを判定する。"""
    msg = str(exc).upper()
    return any(
        kw in msg
        for kw in (
            "429",
            "500",
            "502",
            "503",
            "504",
            "RESOURCE_EXHAUSTED",
            "UNAVAILABLE",
            "DEADLINE_EXCEEDED",
            "HIGH DEMAND",
            "OVERLOADED",
        )
    )


def analyze_flyer_with_gemini(
    client: genai.Client,
    store_name: str,
    images: list[FlyerImage],
    today_jst: datetime,
) -> tuple[str, str, list[FlyerItem], list[DetailedFlyerItem]]:
    """Gemini API でチラシ画像を解析する。503/429時はリトライし、混雑時はフォールバックモデルへ切り替える。"""
    prompt = build_prompt(store_name, today_jst)
    contents: list[Any] = [prompt]
    for img in images:
        contents.append(types.Part.from_bytes(data=img.data, mime_type=img.mime_type))

    models_to_try = [GEMINI_MODEL]
    if GEMINI_FALLBACK_MODEL and GEMINI_FALLBACK_MODEL != GEMINI_MODEL:
        models_to_try.append(GEMINI_FALLBACK_MODEL)

    last_error: Exception | None = None
    for m_idx, model_name in enumerate(models_to_try):
        max_attempts = 3 if m_idx == 0 else 2
        for attempt in range(1, max_attempts + 1):
            try:
                if m_idx > 0 and attempt == 1:
                    logger.warning("  %s へフォールバックして解析を再試行します...", model_name)
                response = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                    ),
                )
                text = (response.text or "").strip()
                return _parse_gemini_json(text)
            except Exception as exc:
                last_error = exc
                if _is_retryable_gemini_error(exc):
                    if attempt < max_attempts:
                        wait_sec = 10 * attempt
                        logger.warning(
                            "  Gemini API一時エラー（%s）のため %d 秒待機してリトライします (%d/%d)...",
                            model_name,
                            wait_sec,
                            attempt,
                            max_attempts,
                        )
                        time.sleep(wait_sec)
                    else:
                        logger.warning("  %s でのリトライ上限に達しました: %s", model_name, exc)
                else:
                    raise
    raise RuntimeError(f"Gemini API呼び出しに失敗しました: {last_error}")


def build_gas_payload(
    today_jst: datetime,
    date_header: str,
    store_results: list[StoreResult],
) -> dict[str, Any]:
    """GASへPOST送信する最新チラシの網羅JSONペイロードを生成する。"""
    stores_payload: list[dict[str, Any]] = []
    for res in store_results:
        stores_payload.append(
            {
                "store_name": res.name,
                "store_type": res.store_type,
                "url": res.url,
                "period": res.period,
                "highlight": res.highlight,
                "error": res.error,
                "items": [
                    {
                        "category": item.category,
                        "name": item.name,
                        "price": item.price,
                        "unit": item.unit,
                        "target_date": item.target_date,
                        "note": item.note,
                    }
                    for item in res.all_items
                ],
            }
        )
    return {
        "updated_at": today_jst.isoformat(),
        "date_label": date_header,
        "stores": stores_payload,
    }


def post_flyer_data_to_gas(
    webhook_url: str,
    auth_token: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """最新チラシデータJSONをGASのWebアプリURLへPOST送信する。"""
    request_body = {
        "action": "update_flyers",
        "auth_token": auth_token,
        "data": payload,
    }
    encoded = json.dumps(request_body, ensure_ascii=False).encode("utf-8")
    req = Request(
        webhook_url,
        data=encoded,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    with urlopen(req, timeout=30) as resp:
        raw_resp = resp.read().decode("utf-8", errors="replace")
        if resp.status >= 400:
            raise RuntimeError(f"GAS送信エラー (HTTP {resp.status}): {raw_resp[:200]}")
        try:
            parsed = json.loads(raw_resp)
            if isinstance(parsed, dict) and parsed.get("status") == "error":
                raise RuntimeError(f"GASエラー応答: {parsed.get('message', raw_resp[:200])}")
            return parsed if isinstance(parsed, dict) else {"raw": raw_resp[:200]}
        except json.JSONDecodeError:
            return {"raw": raw_resp[:200]}


def _group_items_by_category(
    store_results: list[StoreResult],
) -> list[tuple[str, list[tuple[StoreResult, FlyerItem]]]]:
    """全店舗の重要特売品をカテゴリ横断でグループ化し、今日限定を先頭に並べる。"""
    buckets: dict[str, list[tuple[StoreResult, FlyerItem]]] = {
        key: [] for key, _ in CATEGORY_ORDER
    }
    for res in store_results:
        for item in res.items:
            cat = _normalize_category(item.category)
            buckets.setdefault(cat, []).append((res, item))

    grouped: list[tuple[str, list[tuple[StoreResult, FlyerItem]]]] = []
    for key, label in CATEGORY_ORDER:
        entries = buckets.get(key) or []
        if not entries:
            continue
        entries.sort(key=lambda pair: (not pair[1].today_only,))
        grouped.append((label, entries))
    return grouped


def build_email_body(date_header: str, store_results: list[StoreResult]) -> str:
    """3行まとめ → 店舗URL → カテゴリ横断比較（重要品のみ）のプレーンテキスト本文を生成する。"""
    lines: list[str] = [f"【今日のひとことまとめ】{date_header}"]
    for res in store_results:
        short, _, dot = get_store_badge(res.store_type, res.name)
        if res.error:
            lines.append(f"{dot} {short}：{res.error}")
        else:
            period_tag = f"（{res.period}）" if res.period and res.period != "不明" else ""
            lines.append(f"{dot} {short}{period_tag}：{res.highlight}")

    lines.append("")
    lines.append("━━ 📷 チラシ写真（HTMLメール内に表示） ━━")
    for res in store_results:
        lines.append(f"■ {res.name}（画像 {len(res.images)}枚）: {res.url}")

    grouped = _group_items_by_category(store_results)
    if grouped:
        lines.append("")
        lines.append("━━ 🔍 カテゴリ横断比較（重要品のみ） ━━")
        for label, entries in grouped:
            lines.append("")
            lines.append(label)
            for res, item in entries:
                short, _, _ = get_store_badge(res.store_type, res.name)
                fire = "🔥" if item.today_only else "　"
                note = f" [{item.note}]" if item.note else ""
                lines.append(f"  [{short}] {fire} {item.name}{note} … {item.price}")

    lines.append("")
    lines.append("※ 価格は本体価格中心の自動要約です。税込価格・詳細はチラシ画像または各店舗ページをご確認ください。")
    return "\n".join(lines)


def _shrink_image_for_email(data: bytes, max_side: int = 1800, quality: int = 75) -> bytes:
    """メール容量上限を超えそうな場合に画像を軽量化する。"""
    try:
        with Image.open(io.BytesIO(data)) as img:
            if max(img.size) > max_side:
                img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            if img.mode in ("RGBA", "LA", "P"):
                img = img.convert("RGB")
            out = io.BytesIO()
            img.save(out, format="JPEG", quality=quality, optimize=True)
            return out.getvalue()
    except Exception:
        return data


def _prepare_email_attachments(
    store_results: list[StoreResult],
) -> tuple[list[tuple[str, str, bytes]], dict[tuple[int, int], str]]:
    """メール埋め込み・添付用の (cid, filename, jpeg_bytes) リストと参照マップを作成する。"""
    raw_items: list[tuple[int, int, str, str, bytes]] = []
    total_bytes = 0
    for s_idx, res in enumerate(store_results):
        safe_name = sanitize_filename(res.name)
        for i_idx, img in enumerate(res.images, start=1):
            cid = make_msgid(domain="flyer-notifier.local")
            filename = f"{safe_name}_{i_idx}.jpg"
            raw_items.append((s_idx, i_idx - 1, cid, filename, img.data))
            total_bytes += len(img.data)

    need_shrink = total_bytes > MAX_EMAIL_ATTACHMENT_BYTES
    if need_shrink:
        logger.info(
            "添付画像の合計サイズが大きいため軽量化します (%.1f MB -> 圧縮)",
            total_bytes / (1024 * 1024),
        )

    attachments: list[tuple[str, str, bytes]] = []
    cid_map: dict[tuple[int, int], str] = {}
    running_bytes = 0
    for s_idx, i_idx, cid, filename, data in raw_items:
        payload = _shrink_image_for_email(data) if need_shrink else data
        if running_bytes + len(payload) > MAX_EMAIL_ATTACHMENT_BYTES:
            logger.warning("メール容量上限のため %s の添付をスキップします。", filename)
            continue
        running_bytes += len(payload)
        attachments.append((cid, filename, payload))
        cid_map[(s_idx, i_idx)] = cid[1:-1]  # <...> を外した Content-ID
    return attachments, cid_map


def build_email_html(
    date_header: str,
    store_results: list[StoreResult],
    cid_map: dict[tuple[int, int], str],
) -> str:
    """3行まとめ → チラシ写真 → カテゴリ横断比較（重要品のみ）のHTMLメール本文を生成する。"""
    parts: list[str] = [
        "<!DOCTYPE html><html><body style='font-family: -apple-system, BlinkMacSystemFont, \"Hiragino Kaku Gothic ProN\", \"Yu Gothic\", sans-serif; color: #222; line-height: 1.5; max-width: 820px; margin: 0 auto; padding: 14px; background: #ffffff;'>",
        # 1. 今日の3行まとめ
        "<div style='background: #f8f9fa; border: 1px solid #e2e6ea; border-radius: 10px; padding: 14px 16px; margin-bottom: 22px;'>",
        f"<div style='font-size: 16px; font-weight: 700; margin-bottom: 10px; color: #111;'>📌 今日のひとことまとめ（{html.escape(date_header)}）</div>",
        "<table style='width: 100%; border-collapse: collapse; font-size: 14px;'>",
    ]

    for res in store_results:
        short, color, _ = get_store_badge(res.store_type, res.name)
        badge_html = (
            f"<span style='display: inline-block; background: {color}; color: #fff; font-size: 12px; font-weight: 700; "
            f"padding: 2px 8px; border-radius: 4px; white-space: nowrap;'>{html.escape(short)}</span>"
        )
        if res.error:
            summary_html = f"<span style='color: #b00020;'>{html.escape(res.error)}</span>"
        else:
            period_html = (
                f"<span style='color: #666; font-size: 12px; margin-right: 6px;'>({html.escape(res.period)})</span>"
                if res.period and res.period != "不明"
                else ""
            )
            summary_html = f"{period_html}<strong>{html.escape(res.highlight)}</strong>"
        parts.append(
            "<tr>"
            f"<td style='padding: 5px 8px 5px 0; vertical-align: top; width: 1%; white-space: nowrap;'>{badge_html}</td>"
            f"<td style='padding: 5px 0; vertical-align: top;'>{summary_html}</td>"
            "</tr>"
        )

    parts.append("</table></div>")

    # 2. チラシ写真
    parts.append(
        "<h2 style='font-size: 17px; margin: 0 0 12px 0; padding-bottom: 6px; border-bottom: 2px solid #222;'>📷 チラシ写真</h2>"
    )
    for s_idx, res in enumerate(store_results):
        short, color, _ = get_store_badge(res.store_type, res.name)
        safe_name = html.escape(res.name)
        safe_url = html.escape(res.url, quote=True)
        store_cids = [
            (i_idx + 1, cid_map[(s_idx, i_idx)])
            for i_idx in range(len(res.images))
            if (s_idx, i_idx) in cid_map
        ]
        parts.append(
            f"<div style='margin-bottom: 20px; border-left: 4px solid {color}; padding-left: 10px;'>"
            f"<div style='margin-bottom: 8px;'>"
            f"<strong style='font-size: 15px;'>{safe_name}</strong> "
            f"<a href='{safe_url}' style='font-size: 12px; color: #1a73e8; text-decoration: none; margin-left: 6px;'>[店舗ページ↗]</a>"
            "</div>"
        )
        if store_cids:
            for page_no, cid_val in store_cids:
                alt = html.escape(f"{res.name} チラシ {page_no}")
                parts.append(
                    f"<img src='cid:{cid_val}' alt='{alt}' style='max-width: 100%; height: auto; border: 1px solid #ddd; border-radius: 6px; display: block; margin-bottom: 8px;' />"
                )
        else:
            parts.append("<p style='font-size: 13px; color: #888; margin: 4px 0;'>チラシ画像なし</p>")
        parts.append("</div>")

    # 3. カテゴリ横断比較（重要品のみ）
    grouped = _group_items_by_category(store_results)
    if grouped:
        parts.append(
            "<h2 style='font-size: 17px; margin: 24px 0 12px 0; padding-bottom: 6px; border-bottom: 2px solid #222;'>🔍 カテゴリ横断比較（重要品のみ）</h2>"
        )
        for label, entries in grouped:
            parts.append(
                f"<div style='margin-bottom: 16px;'>"
                f"<div style='font-size: 14px; font-weight: 700; background: #f1f3f4; padding: 6px 10px; border-radius: 6px; margin-bottom: 4px;'>{html.escape(label)}</div>"
                "<table style='width: 100%; border-collapse: collapse; font-size: 14px;'>"
            )
            for res, item in entries:
                short, color, _ = get_store_badge(res.store_type, res.name)
                badge_html = (
                    f"<span style='display: inline-block; background: {color}; color: #fff; font-size: 11px; font-weight: 700; "
                    f"padding: 1px 6px; border-radius: 3px; white-space: nowrap;'>{html.escape(short)}</span>"
                )
                today_html = (
                    "<span style='display: inline-block; background: #fff0e6; color: #d9480f; border: 1px solid #ffd8a8; "
                    "font-size: 11px; font-weight: 700; padding: 0 5px; border-radius: 3px; margin-right: 4px;'>🔥今日</span>"
                    if item.today_only
                    else ""
                )
                note_html = (
                    f" <span style='font-size: 11px; color: #666;'>({html.escape(item.note)})</span>"
                    if item.note
                    else ""
                )
                parts.append(
                    "<tr style='border-bottom: 1px solid #eee;'>"
                    f"<td style='padding: 7px 6px 7px 2px; width: 1%; white-space: nowrap;'>{badge_html}</td>"
                    f"<td style='padding: 7px 6px;'>{today_html}{html.escape(item.name)}{note_html}</td>"
                    f"<td style='padding: 7px 2px 7px 8px; text-align: right; white-space: nowrap; font-weight: 700; color: #c92a2a; font-size: 15px;'>{html.escape(item.price)}</td>"
                    "</tr>"
                )
            parts.append("</table></div>")

    parts.append(
        "<p style='font-size: 12px; color: #666; margin-top: 20px; border-top: 1px solid #e0e0e0; padding-top: 10px;'>"
        "※ 価格は本体価格中心の自動要約です。税込価格・詳細は上のチラシ画像または各店舗ページをご確認ください。</p>"
    )
    parts.append("</body></html>")
    return "\n".join(parts)


def send_gmail_notification(
    gmail_address: str,
    app_password: str,
    to_address: str,
    subject: str,
    date_header: str,
    store_results: list[StoreResult],
) -> None:
    """Gmail (SMTP over SSL: smtp.gmail.com:465) 経由でチラシ画像付きHTMLメールを送信する。"""
    plain_body = build_email_body(date_header, store_results)
    attachments, cid_map = _prepare_email_attachments(store_results)
    html_body = build_email_html(date_header, store_results, cid_map)

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = gmail_address
    msg["To"] = to_address
    msg.set_content(plain_body, subtype="plain", charset="utf-8")
    msg.add_alternative(html_body, subtype="html", charset="utf-8")

    html_part = msg.get_payload()[1]
    for cid, filename, payload in attachments:
        html_part.add_related(
            payload,
            maintype="image",
            subtype="jpeg",
            cid=cid,
            filename=filename,
        )

    cleaned_password = app_password.replace(" ", "")
    with smtplib.SMTP_SSL(GMAIL_SMTP_HOST, GMAIL_SMTP_PORT, timeout=60) as server:
        server.login(gmail_address, cleaned_password)
        server.send_message(msg)


def load_stores(stores_path: Path, store_filter: str | None = None) -> list[dict[str, Any]]:
    """stores.jsonから有効な店舗リストを読み込む。"""
    with stores_path.open("r", encoding="utf-8") as f:
        stores: list[dict[str, Any]] = json.load(f)

    active = [s for s in stores if s.get("enabled", True)]
    if store_filter:
        active = [s for s in active if store_filter in s["name"]]
    return active


def export_web_app(
    today_jst: datetime,
    date_header: str,
    store_results: list[StoreResult],
    web_src_dir: Path,
    out_dir: Path,
) -> Path:
    """GitHub Pages等でそのまま配信できる静的PWA Webアプリ一式と最新チラシデータを出力する。"""
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    if web_src_dir.exists():
        for src_file in web_src_dir.iterdir():
            if src_file.is_file():
                shutil.copy2(src_file, out_dir / src_file.name)

    data_dir = out_dir / "data"
    images_root = data_dir / "images"
    images_root.mkdir(parents=True, exist_ok=True)

    stores_web: list[dict[str, Any]] = []
    for idx, res in enumerate(store_results):
        badge_label, badge_color, _ = get_store_badge(res.store_type, res.name)
        folder_slug = f"{idx + 1:02d}_{sanitize_filename(res.store_type)}"
        store_img_dir = images_root / folder_slug
        image_rel_paths: list[str] = []

        if res.images:
            store_img_dir.mkdir(parents=True, exist_ok=True)
            for p_idx, img in enumerate(res.images, start=1):
                fname = f"flyer_{p_idx}.jpg"
                (store_img_dir / fname).write_bytes(img.data)
                image_rel_paths.append(f"data/images/{folder_slug}/{fname}")

        stores_web.append(
            {
                "store_name": res.name,
                "store_type": res.store_type,
                "badge_label": badge_label,
                "badge_color": badge_color,
                "url": res.url,
                "period": res.period,
                "highlight": res.highlight,
                "error": res.error,
                "images": image_rel_paths,
                "summary_items": [
                    {
                        "category": item.category,
                        "name": item.name,
                        "price": item.price,
                        "today_only": item.today_only,
                        "note": item.note,
                    }
                    for item in res.items
                ],
                "items": [
                    {
                        "category": item.category,
                        "name": item.name,
                        "price": item.price,
                        "unit": item.unit,
                        "target_date": item.target_date,
                        "note": item.note,
                    }
                    for item in res.all_items
                ],
            }
        )

    web_payload = {
        "updated_at": today_jst.isoformat(),
        "date_label": date_header,
        "stores": stores_web,
    }
    (data_dir / "flyer_data.json").write_text(
        json.dumps(web_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return out_dir


def compute_exit_code(store_results: list[StoreResult], fatal_error: bool) -> int:
    """バッチ全体の終了コードを決定する。一部店舗のみの一時エラーは公開続行のため0を返す。"""
    if fatal_error:
        return 1
    if not store_results:
        return 0
    error_count = sum(1 for r in store_results if r.error)
    if error_count == len(store_results):
        return 1
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="スーパーのチラシを取得・Gemini解析してGmailで通知します。"
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="取得したチラシ画像を debug_images/ に保存します。",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="メール送信・GAS送信を行わず、結果を標準出力に表示します。",
    )
    parser.add_argument(
        "--no-mail",
        action="store_true",
        help="Gmail送信をスキップします（Webアプリ出力・GAS送信のみ行う場合）。",
    )
    parser.add_argument(
        "--export-web",
        type=Path,
        default=None,
        help="静的Webアプリ（PWA）の出力先ディレクトリ（例: web_dist）。",
    )
    parser.add_argument(
        "--skip-ai",
        action="store_true",
        help="Gemini API解析をスキップし、画像取得のみテストします。",
    )
    parser.add_argument(
        "--store",
        type=str,
        default=None,
        help="指定した文字列を含む店舗のみ処理します（例: --store イオン）。",
    )
    parser.add_argument(
        "--stores-file",
        type=Path,
        default=Path(__file__).resolve().parent / "stores.json",
        help="店舗リストJSONのパス（デフォルト: stores.json）。",
    )
    return parser.parse_args()


def main() -> int:
    load_dotenv()
    args = parse_args()

    today_jst = datetime.now(JST)
    weekday = WEEKDAYS_JA[today_jst.weekday()]
    date_header = f"{today_jst.year}年{today_jst.month}月{today_jst.day}日（{weekday}）"
    logger.info("=== チラシ通知バッチ開始 (%s) ===", date_header)

    gemini_api_key = os.getenv("GEMINI_API_KEY", "").strip()
    gmail_address = os.getenv("GMAIL_ADDRESS", "").strip()
    gmail_app_password = os.getenv("GMAIL_APP_PASSWORD", "").strip()
    mail_to_address = os.getenv("MAIL_TO_ADDRESS", "").strip() or gmail_address
    gas_webhook_url = os.getenv("GAS_WEBHOOK_URL", "").strip()
    gas_auth_token = os.getenv("GAS_AUTH_TOKEN", "").strip()

    if not args.skip_ai and not gemini_api_key:
        logger.error("環境変数 GEMINI_API_KEY が設定されていません。.env を確認してください。")
        return 1
    if not args.dry_run and not args.skip_ai and not args.no_mail:
        if not gmail_address or not gmail_app_password:
            logger.error(
                "環境変数 GMAIL_ADDRESS または GMAIL_APP_PASSWORD が設定されていません。.env を確認してください。"
            )
            return 1

    stores = load_stores(args.stores_file, args.store)
    if not stores:
        logger.warning("処理対象の店舗が見つかりませんでした。")
        return 0

    gemini_client = genai.Client(api_key=gemini_api_key) if not args.skip_ai else None
    project_root = Path(__file__).resolve().parent
    store_results: list[StoreResult] = []
    fatal_error = False

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for idx, store in enumerate(stores):
                store_name = store["name"]
                store_type = store.get("type", "generic").lower()
                store_url = store["url"]
                logger.info("[%d/%d] %s の処理を開始...", idx + 1, len(stores), store_name)

                context = browser.new_context(
                    viewport={"width": 1440, "height": 2000},
                    device_scale_factor=2,
                    locale="ja-JP",
                    timezone_id="Asia/Tokyo",
                    user_agent=USER_AGENT,
                )
                images: list[FlyerImage] = []
                try:
                    images = extract_flyer_images(context, store, today_jst)
                    logger.info("  取得画像数: %d 枚", len(images))

                    if args.debug and images:
                        saved_dir = save_debug_images(images, store_name, today_jst, project_root)
                        logger.info("  デバッグ画像を保存しました: %s", saved_dir)

                    if not images:
                        logger.info("  %s は本日のチラシ掲載なし（または取得対象なし）。", store_name)
                        store_results.append(
                            StoreResult(
                                name=store_name,
                                store_type=store_type,
                                url=store_url,
                                period="",
                                highlight="本日はチラシ掲載なし",
                                items=[],
                                all_items=[],
                                images=[],
                            )
                        )
                        continue

                    if args.skip_ai:
                        continue

                    assert gemini_client is not None
                    logger.info("  Gemini (%s) で解析中...", GEMINI_MODEL)
                    period, highlight, items, all_items = analyze_flyer_with_gemini(
                        client=gemini_client,
                        store_name=store_name,
                        images=images,
                        today_jst=today_jst,
                    )
                    logger.info("  抽出商品数: 要約 %d 件 / 網羅 %d 件", len(items), len(all_items))
                    store_results.append(
                        StoreResult(
                            name=store_name,
                            store_type=store_type,
                            url=store_url,
                            period=period,
                            highlight=highlight,
                            items=items,
                            all_items=all_items,
                            images=images,
                        )
                    )

                except Exception as exc:
                    logger.exception("  %s の処理中にエラーが発生しました: %s", store_name, exc)
                    if images:
                        friendly_msg = (
                            "AI解析が一時混雑のためスキップ（チラシ画像は閲覧可能）"
                            if _is_retryable_gemini_error(exc)
                            else "AI解析エラー（チラシ画像は閲覧可能）"
                        )
                        store_results.append(
                            StoreResult(
                                name=store_name,
                                store_type=store_type,
                                url=store_url,
                                period="",
                                highlight=friendly_msg,
                                items=[],
                                all_items=[],
                                images=images,
                            )
                        )
                    else:
                        store_results.append(
                            StoreResult(
                                name=store_name,
                                store_type=store_type,
                                url=store_url,
                                period="不明",
                                highlight="",
                                items=[],
                                all_items=[],
                                images=[],
                                error="チラシの取得に失敗しました",
                            )
                        )
                finally:
                    context.close()

                # 無料枠RPM制限回避のため店舗間で待機
                if idx < len(stores) - 1:
                    logger.info("  レート制限回避のため %d 秒待機します...", STORE_SLEEP_SECONDS)
                    time.sleep(STORE_SLEEP_SECONDS)
        finally:
            browser.close()

    if not args.skip_ai and store_results:
        subject = f"【{date_header}】スーパー特売チラシまとめ"
        body = build_email_body(date_header, store_results)
        total_images = sum(len(r.images) for r in store_results)
        gas_payload = build_gas_payload(today_jst, date_header, store_results)
        total_all_items = sum(len(r.all_items) for r in store_results)

        if args.debug:
            json_path = project_root / "debug_images" / today_jst.strftime("%Y%m%d") / "flyer_data.json"
            json_path.parent.mkdir(parents=True, exist_ok=True)
            json_path.write_text(json.dumps(gas_payload, ensure_ascii=False, indent=2), encoding="utf-8")
            logger.info("デバッグ用チラシJSONを保存しました: %s (全%d品)", json_path, total_all_items)

        if args.export_web:
            web_dir = export_web_app(
                today_jst=today_jst,
                date_header=date_header,
                store_results=store_results,
                web_src_dir=project_root / "web",
                out_dir=args.export_web,
            )
            logger.info("Webアプリを出力しました: %s (画像: %d枚)", web_dir, total_images)

        if args.dry_run:
            print("\n" + "=" * 60)
            print(f"Subject: {subject}")
            print(f"To: {mail_to_address or '(未設定)'}")
            print(f"Images: {total_images} 枚 / GAS用網羅データ: {total_all_items} 品")
            print("=" * 60)
            print(body)
            print("=" * 60 + "\n")
        else:
            if not args.no_mail:
                logger.info("Gmailへ通知を送信中... (宛先: %s, 画像: %d枚)", mail_to_address, total_images)
                send_gmail_notification(
                    gmail_address=gmail_address,
                    app_password=gmail_app_password,
                    to_address=mail_to_address,
                    subject=subject,
                    date_header=date_header,
                    store_results=store_results,
                )
                logger.info("Gmail送信完了。")
            else:
                logger.info("--no-mail 指定のため Gmail 送信をスキップしました。")

            if gas_webhook_url and gas_auth_token:
                try:
                    logger.info("GASへ最新チラシデータを送信中... (全%d品)", total_all_items)
                    gas_resp = post_flyer_data_to_gas(
                        webhook_url=gas_webhook_url,
                        auth_token=gas_auth_token,
                        payload=gas_payload,
                    )
                    logger.info("GAS送信完了: %s", gas_resp)
                except Exception as exc:
                    fatal_error = True
                    logger.exception("GASへのチラシデータ送信に失敗しました: %s", exc)
            elif gas_webhook_url or gas_auth_token:
                logger.warning("GAS_WEBHOOK_URL と GAS_AUTH_TOKEN の片方のみ設定されているため、GAS送信をスキップしました。")

    store_error_count = sum(1 for r in store_results if r.error)
    if store_error_count > 0 and store_error_count < len(store_results):
        logger.warning(
            "一部店舗（%d/%d件）でエラーが発生しましたが、正常取得分の公開を続行します。",
            store_error_count,
            len(store_results),
        )

    logger.info("=== チラシ通知バッチ終了 ===")
    return compute_exit_code(store_results, fatal_error)


if __name__ == "__main__":
    sys.exit(main())
