# flyer-notifier 現状引き継ぎメモ

## プロジェクト概要
スーパーのチラシ画像を Playwright で取得し、Gemini API（`gemini-3.5-flash`）で特売品を抽出して Gmail（SMTP over SSL）で通知する Python バッチプロジェクト。

## ディレクトリ構成（作成済み）
```text
flyer-notifier/
├── .github/workflows/daily_flyer.yml  # 毎日 7:30 JST (22:30 UTC) 自動実行 + 手動実行
├── .env                               # ユーザー編集済み（GEMINI_API_KEY, GMAIL_ADDRESS, GMAIL_APP_PASSWORD, MAIL_TO_ADDRESS）
├── .env.example                       # 環境変数テンプレート
├── .gitignore                         # .env, venv/, __pycache__/, debug_images/ 等を除外
├── stores.json                        # 対象店舗3件を登録済み
├── main.py                            # 画像取得 → Gemini解析 → Gmail送信のメイン処理
├── requirements.txt                   # google-genai, playwright, python-dotenv, Pillow
└── venv/                              # 仮想環境作成済み・パッケージ＆Playwright Chromiumインストール済み
```

## 対象店舗（`stores.json`）
1. **いなげや 上尾沼南駅前店** (`type: "inageya"`)
   - URL: `https://stores.inageya.co.jp/store/?s=140`
2. **イオンスタイル上尾** (`type: "aeon"`)
   - URL: `https://www.aeon.com/store/%E3%82%A4%E3%82%AA%E3%83%B3/%E3%82%A4%E3%82%AA%E3%83%B3%E3%82%B9%E3%82%BF%E3%82%A4%E3%83%AB%E4%B8%8A%E5%B0%BE/flyer/`
3. **ヤオコー 大宮市場店** (`type: "yaoko"`)
   - URL: `https://www.yaoko-net.com/store/store01/245.html`

## 完了済み事項
- ファイル一式の作成
- 仮想環境 `venv/` の作成、`requirements.txt` のインストール、`playwright install chromium` の実行
- モデル設定：`gemini-3.5-flash`（`google-genai` SDK）
- 通知方式：Gmail SMTP（`smtp.gmail.com:465`, `SMTP_SSL`, `email.mime.text.MIMEText`）
- ユーザーによる `.env` の編集完了
- 構文チェック（`py_compile`）および `--help` / ヘルパー関数の単体確認済み

## これから行うこと（ローカル動作確認 & 必要に応じた修正）
1. **画像取得＆Gemini解析のドライラン確認**
   ```bash
   cd flyer-notifier
   ./venv/bin/python main.py --debug --dry-run
   ```
   - 各店舗でチラシ本体画像が正しく `debug_images/<YYYYMMDD>/<店舗名>/` に保存されているか確認する（広告バナーやトップページだけの誤取得になっていないか）。
   - Gemini API（`gemini-3.5-flash`）の呼び出しが成功し、モデル名エラーやプロンプト出力崩れがないか確認する。
2. **不具合があれば `main.py` を修正**
   - 特定店舗でチラシ画像が取れていない場合は、実際のDOM構造（iframe / サムネイル / canvas / 別タブ遷移等）に合わせて `extract_flyer_images` の店舗別処理を改善する。
   - `gemini-3.5-flash` がAPI側で未対応・名称不一致エラーになる場合は利用可能なモデル名を確認して報告または修正する。
3. **Gmail 送信の本番テスト**
   ```bash
   ./venv/bin/python main.py --debug
   ```
   - 全3店舗のまとめメールが Gmail に正常送信されることを確認する。

## 注意事項
- `.env` の中身（APIキー・アプリパスワード）はログや出力に表示しないこと。
- 確認完了後、不要であれば `debug_images/` は削除して問題ない（`.gitignore` 対象）。
