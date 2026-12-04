/**
 * スーパー特売チラシ LINE Bot (Google Apps Script)
 *
 * 1. main.py からの POST (action: "update_flyers") を受け取り、最新チラシJSONをGoogleドライブに上書き保存
 * 2. LINE Messaging API からの Webhook を受け取り、保存済みチラシデータをもとに Gemini API (gemini-3.5-flash-lite) で回答を返信
 *
 * 必要なスクリプトプロパティ:
 *   - GEMINI_API_KEY            : Google AI Studio の Gemini API キー
 *   - LINE_CHANNEL_ACCESS_TOKEN : LINE Messaging API のチャネルアクセストークン（長期）
 *   - GAS_AUTH_TOKEN            : main.py からの更新リクエスト認証用の任意トークン文字列
 *   - GITHUB_PAT                : GitHub Actions (workflow_dispatch) 起動用の Fine-grained PAT (Actions: Read and write)
 * （自動保存されるプロパティ）
 *   - FLYER_DATA_FILE_ID        : Googleドライブ上の flyer_latest.json のファイルID
 */

const GEMINI_MODEL = "gemini-3.5-flash-lite";
const GEMINI_FALLBACK_MODEL = "gemini-3.5-flash";
const FLYER_FILENAME = "flyer_latest.json";
const LINE_REPLY_API = "https://api.line.me/v2/bot/message/reply";
const GITHUB_OWNER = "norin1114";
const GITHUB_REPO = "flyer-notifier";
const GITHUB_WORKFLOW_FILE = "daily_flyer.yml";
const GITHUB_REF = "main";

/**
 * ヘルスチェック用 GET エンドポイント
 */
function doGet() {
  const saved = loadFlyerData_();
  return jsonResponse_({
    status: "ok",
    has_data: Boolean(saved),
    updated_at: saved ? saved.updated_at : null,
    store_count: saved && Array.isArray(saved.stores) ? saved.stores.length : 0,
  });
}

/**
 * メインの POST エンドポイント（チラシデータ更新 & LINE Webhook 兼用）
 */
function doPost(e) {
  try {
    if (!e || !e.postData || !e.postData.contents) {
      return jsonResponse_({ status: "error", message: "Empty request body" });
    }

    const body = JSON.parse(e.postData.contents);

    // A. main.py からのチラシデータ更新リクエスト
    if (body && body.action === "update_flyers") {
      return handleFlyerUpdate_(body);
    }

    // B. LINE Messaging API からの Webhook リクエスト
    if (body && Array.isArray(body.events)) {
      handleLineWebhook_(body.events);
      return jsonResponse_({ status: "ok" });
    }

    return jsonResponse_({ status: "ignored", message: "Unknown payload" });
  } catch (err) {
    console.error("doPost error:", err);
    return jsonResponse_({ status: "error", message: String(err) });
  }
}

/**
 * A. チラシデータ更新処理（トークン検証 → Googleドライブの単一JSONファイルへ上書き保存）
 */
function handleFlyerUpdate_(body) {
  const props = PropertiesService.getScriptProperties();
  const expectedToken = (props.getProperty("GAS_AUTH_TOKEN") || "").trim();

  if (!expectedToken) {
    return jsonResponse_({
      status: "error",
      message: "GAS_AUTH_TOKEN is not configured in Script Properties",
    });
  }

  const providedToken = String(body.auth_token || "").trim();
  if (!providedToken || providedToken !== expectedToken) {
    return jsonResponse_({ status: "error", message: "Unauthorized" });
  }

  if (!body.data || typeof body.data !== "object") {
    return jsonResponse_({ status: "error", message: "Missing flyer data" });
  }

  const fileId = saveFlyerData_(body.data);
  const storeCount = Array.isArray(body.data.stores) ? body.data.stores.length : 0;
  const itemCount = Array.isArray(body.data.stores)
    ? body.data.stores.reduce((acc, s) => acc + (Array.isArray(s.items) ? s.items.length : 0), 0)
    : 0;

  return jsonResponse_({
    status: "ok",
    file_id: fileId,
    updated_at: body.data.updated_at || null,
    stores: storeCount,
    items: itemCount,
  });
}

/**
 * B. LINE Webhook イベント処理
 */
function handleLineWebhook_(events) {
  for (let i = 0; i < events.length; i++) {
    const event = events[i];
    if (
      !event ||
      event.type !== "message" ||
      !event.message ||
      event.message.type !== "text" ||
      !event.replyToken
    ) {
      continue;
    }

    const userText = String(event.message.text || "").trim();
    if (!userText) {
      continue;
    }

    let replyText = "";
    try {
      const flyerData = loadFlyerData_();
      if (!flyerData) {
        replyText = "まだチラシデータが保存されていません。朝の自動更新後に再度お試しください。";
      } else {
        replyText = askGeminiAboutFlyers_(userText, flyerData);
      }
    } catch (err) {
      console.error("LINE event handling error:", err);
      replyText = "申し訳ありません、チラシの検索中にエラーが発生しました。少し時間をおいて再度お試しください。";
    }

    replyToLine_(event.replyToken, replyText);
  }
}

/**
 * Googleドライブ上の単一JSONファイルに最新チラシデータを上書き保存する
 */
function saveFlyerData_(dataObj) {
  const props = PropertiesService.getScriptProperties();
  const jsonText = JSON.stringify(dataObj, null, 2);
  let fileId = props.getProperty("FLYER_DATA_FILE_ID");

  if (fileId) {
    try {
      const existing = DriveApp.getFileById(fileId);
      existing.setContent(jsonText);
      return fileId;
    } catch (err) {
      console.warn("Existing file not accessible, recreating:", err);
    }
  }

  // 同名ファイルが既にあれば再利用し、なければ新規作成
  const iter = DriveApp.getFilesByName(FLYER_FILENAME);
  let file;
  if (iter.hasNext()) {
    file = iter.next();
    file.setContent(jsonText);
  } else {
    file = DriveApp.createFile(FLYER_FILENAME, jsonText, MimeType.PLAIN_TEXT);
  }

  fileId = file.getId();
  props.setProperty("FLYER_DATA_FILE_ID", fileId);
  return fileId;
}

/**
 * Googleドライブから最新チラシデータJSONを読み込む
 */
function loadFlyerData_() {
  const props = PropertiesService.getScriptProperties();
  const fileId = props.getProperty("FLYER_DATA_FILE_ID");

  if (fileId) {
    try {
      const content = DriveApp.getFileById(fileId).getBlob().getDataAsString("UTF-8");
      return JSON.parse(content);
    } catch (err) {
      console.warn("Failed to load by FLYER_DATA_FILE_ID:", err);
    }
  }

  const iter = DriveApp.getFilesByName(FLYER_FILENAME);
  if (iter.hasNext()) {
    const file = iter.next();
    props.setProperty("FLYER_DATA_FILE_ID", file.getId());
    return JSON.parse(file.getBlob().getDataAsString("UTF-8"));
  }
  return null;
}

/**
 * Gemini API (gemini-3.5-flash-lite) にチラシデータと質問を渡して回答を生成する
 */
function askGeminiAboutFlyers_(userQuestion, flyerData) {
  const apiKey = (PropertiesService.getScriptProperties().getProperty("GEMINI_API_KEY") || "").trim();
  if (!apiKey) {
    throw new Error("GEMINI_API_KEY is not configured in Script Properties");
  }

  const nowJst = Utilities.formatDate(new Date(), "Asia/Tokyo", "yyyy年M月d日(E) HH:mm");
  const flyerJsonStr = JSON.stringify(flyerData);

  const prompt = [
    "あなたは親切で優秀なスーパーの買い物相談アシスタントです。",
    "現在時刻（日本時間）: " + nowJst,
    "以下の最新チラシデータ（JSON）をもとに、ユーザーの質問にLINEで読みやすく簡潔に回答してください。",
    "",
    "【回答ルール】",
    "1. どの店舗で何を買うのが一番お得か、結論を最初にわかりやすく伝える。",
    "2. 複数店舗に該当商品・関連食材がある場合は、店舗ごとの価格・単位・対象日（本日限り等）を箇条書きで比較する。",
    "3. 「カレーの材料」「鍋の具材」など料理ベースの質問の場合は、必要な食材ごとにチラシに載っている最安・おすすめ店舗をまとめる。",
    "4. チラシデータに記載がない商品については、推測で価格を作らず「今回のチラシには記載がありませんでした」と正直に伝える。",
    "5. LINEトークで読みやすいよう、過度なMarkdown記法（**や###など）は避け、絵文字や「・」でコンパクトに整形する（目安300〜600文字以内）。",
    "6. 最後にデータ更新日（" + (flyerData.date_label || flyerData.updated_at || "不明") + "）を1行添える。",
    "",
    "【最新チラシデータ】",
    flyerJsonStr,
    "",
    "【ユーザーの質問】",
    userQuestion,
  ].join("\n");

  const payload = {
    contents: [
      {
        parts: [{ text: prompt }],
      },
    ],
  };

  const models = [GEMINI_MODEL, GEMINI_FALLBACK_MODEL];
  let lastErr = "";

  for (let m = 0; m < models.length; m++) {
    const model = models[m];
    const url =
      "https://generativelanguage.googleapis.com/v1/models/" +
      model +
      ":generateContent?key=" +
      encodeURIComponent(apiKey);

    for (let attempt = 1; attempt <= 2; attempt++) {
      const resp = UrlFetchApp.fetch(url, {
        method: "post",
        contentType: "application/json",
        payload: JSON.stringify(payload),
        muteHttpExceptions: true,
      });

      const code = resp.getResponseCode();
      const text = resp.getContentText("UTF-8");
      if (code >= 200 && code < 300) {
        const parsed = JSON.parse(text);
        const candidate =
          parsed &&
          parsed.candidates &&
          parsed.candidates[0] &&
          parsed.candidates[0].content &&
          parsed.candidates[0].content.parts &&
          parsed.candidates[0].content.parts[0] &&
          parsed.candidates[0].content.parts[0].text;
        return (candidate || "回答を生成できませんでした。").trim();
      }

      lastErr = "Gemini API error (" + model + ") HTTP " + code + ": " + text.slice(0, 300);
      if (code === 429 || code === 500 || code === 502 || code === 503 || code === 504) {
        Utilities.sleep(1500 * attempt);
        continue;
      }
      throw new Error(lastErr);
    }
  }
  throw new Error(lastErr || "Gemini API error");
}

/**
 * LINE Messaging API (Reply API) でユーザーへ返信する
 */
function replyToLine_(replyToken, messageText) {
  const channelAccessToken = (
    PropertiesService.getScriptProperties().getProperty("LINE_CHANNEL_ACCESS_TOKEN") || ""
  ).trim();

  if (!channelAccessToken) {
    throw new Error("LINE_CHANNEL_ACCESS_TOKEN is not configured in Script Properties");
  }

  // LINEの1メッセージ上限（5000文字）に収める
  const safeText = messageText.length > 4800 ? messageText.slice(0, 4800) + "\n…" : messageText;

  const resp = UrlFetchApp.fetch(LINE_REPLY_API, {
    method: "post",
    contentType: "application/json",
    headers: {
      Authorization: "Bearer " + channelAccessToken,
    },
    payload: JSON.stringify({
      replyToken: replyToken,
      messages: [
        {
          type: "text",
          text: safeText,
        },
      ],
    }),
    muteHttpExceptions: true,
  });

  const code = resp.getResponseCode();
  if (code < 200 || code >= 300) {
    console.error("LINE Reply API error:", code, resp.getContentText("UTF-8"));
  }
}

/**
 * JSON レスポンス生成ヘルパー
 */
function jsonResponse_(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(
    ContentService.MimeType.JSON
  );
}

/**
 * 時間主導トリガー用: GitHub Actions の daily_flyer.yml (workflow_dispatch) を起動する
 * GAS の「トリガー」から毎日 午前7時〜8時 などに設定して使用する。
 */
function triggerDailyFlyerWorkflow() {
  const token = (
    PropertiesService.getScriptProperties().getProperty("GITHUB_PAT") || ""
  ).trim();
  if (!token) {
    throw new Error("GITHUB_PAT is not configured in Script Properties");
  }

  const url =
    "https://api.github.com/repos/" +
    GITHUB_OWNER +
    "/" +
    GITHUB_REPO +
    "/actions/workflows/" +
    GITHUB_WORKFLOW_FILE +
    "/dispatches";

  const resp = UrlFetchApp.fetch(url, {
    method: "post",
    contentType: "application/json",
    headers: {
      Authorization: "Bearer " + token,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "flyer-notifier-gas-trigger",
    },
    payload: JSON.stringify({ ref: GITHUB_REF }),
    muteHttpExceptions: true,
  });

  const code = resp.getResponseCode();
  if (code !== 204) {
    throw new Error(
      "GitHub workflow_dispatch failed (HTTP " +
        code +
        "): " +
        resp.getContentText("UTF-8").slice(0, 300)
    );
  }

  console.log("GitHub Actions workflow_dispatch triggered successfully (" + GITHUB_WORKFLOW_FILE + ").");
}

/**
 * GASエディタ上での動作確認用テスト関数（LINE送信せずログ出力のみ）
 */
function testAskGemini() {
  const flyerData = loadFlyerData_();
  if (!flyerData) {
    console.log("チラシデータが未保存です。先に main.py から送信してください。");
    return;
  }
  const answer = askGeminiAboutFlyers_("豚肉はどこが安い？", flyerData);
  console.log(answer);
}
