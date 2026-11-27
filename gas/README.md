# LINE Bot 連携（Google Apps Script）セットアップ手順

`main.py` が毎朝解析した全店舗のチラシデータを Google Apps Script（GAS）経由で Google ドライブ（`flyer_latest.json`）に保存し、LINE Bot から「買いたいもの」を質問すると Gemini API（`gemini-3.5-flash-lite`）がお得な店舗を回答します。

---

## 1. スクリプトプロパティ一覧

GAS エディタの **「プロジェクトの設定」→「スクリプト プロパティ」** に以下の3つを登録してください。

| プロパティ名 | 内容 |
| --- | --- |
| `GEMINI_API_KEY` | Google AI Studio で発行した Gemini API キー |
| `LINE_CHANNEL_ACCESS_TOKEN` | LINE Developers の Messaging API チャネルアクセストークン（長期） |
| `GAS_AUTH_TOKEN` | `main.py` からのデータ更新リクエスト認証用の任意のランダム文字列（例: 32文字以上の英数字） |

> ※ 初回のチラシデータ保存時に、Google ドライブ上の `flyer_latest.json` のファイルIDが `FLYER_DATA_FILE_ID` として自動的にスクリプトプロパティに記録されます（手動設定不要）。

---

## 2. GAS のデプロイ手順

1. [Google Apps Script](https://script.google.com/) を開き、**「新しいプロジェクト」** を作成する（例: `flyer-line-bot`）。
2. デフォルトの `コード.gs` の中身をすべて消し、本リポジトリの [`gas/Code.gs`](./Code.gs) を貼り付けて保存する。
3. 左メニューの **「プロジェクトの設定（歯車アイコン）」** を開き、上記3つのスクリプトプロパティを追加して保存する。
4. 右上の **「デプロイ」→「新しいデプロイ」** をクリックする。
   - 種類の選択：**ウェブアプリ**
   - 次のユーザーとして実行：**自分**
   - アクセスできるユーザー：**全員**（LINE Messaging API や GitHub Actions からアクセスするため必須）
5. 初回は Google ドライブ・外部リクエストのアクセス承認画面が出るので許可する。
6. 発行された **ウェブアプリ URL**（`https://script.google.com/macros/s/.../exec`）をコピーする。

> ※ `Code.gs` を後から編集した場合は、**「デプロイ」→「デプロイを管理」→ 編集アイコン → バージョンを「新バージョン」に変更して「デプロイ」** を実行すると、URLを変えずに反映できます。

---

## 3. LINE Developers の設定

1. [LINE Developers Console](https://developers.line.biz/console/) で Messaging API チャネルを作成する（作成済みの場合は対象チャネルを開く）。
2. **「Messaging API設定」** タブを開く：
   - **Webhook URL** に手順2でコピーした GAS のウェブアプリ URL を貼り付けて「更新」→「検証」する。
   - **Webhookの利用** を **オン** にする。
   - **チャネルアクセストークン（長期）** を発行し、GAS のスクリプトプロパティ `LINE_CHANNEL_ACCESS_TOKEN` に設定する。
3. （任意）LINE Official Account Manager の応答設定で「応答メッセージ」をオフ、「Webhook」をオンにしておくと自動定型文が返らずスッキリします。
4. チャネルの QR コードから Bot を友だち追加する。

---

## 4. `flyer-notifier`（ローカル `.env` / GitHub Actions）への設定

- **ローカル実行（`.env`）**：
  ```env
  GAS_WEBHOOK_URL=https://script.google.com/macros/s/xxxxxxxx/exec
  GAS_AUTH_TOKEN=GASに設定したのと同じトークン文字列
  ```
- **GitHub Actions（リポジトリの Settings → Secrets and variables → Actions）**：
  - `GAS_WEBHOOK_URL`
  - `GAS_AUTH_TOKEN`

設定後に `python main.py` を実行すると、Gmail 送信後に自動で最新チラシ JSON が GAS へ POST 送信されます。

---

## 5. 動作確認

1. ブラウザで GAS のウェブアプリ URL にアクセスし、`{"status":"ok","has_data":true,"store_count":3,...}` が返ることを確認する。
2. LINE Bot に「鶏むね肉どこが安い？」「カレーの材料を買いたい」などと送信し、最新チラシに基づく回答が返ってくれば完了です。
