# sigil-raven-mail

Sigil 言語によるメール配信コンポーネント（ADR 0071: Raven Mail 配信基盤）。

## 仕様とアーキテクチャ

Sigil リポジトリの `docs/decisions/0071-raven-mail.md`（決定 1〜7）に準拠したメール配信実装です。

### 第1段（Issue #2: メールデータ型と SMTP クライアント核）

- **上限値定義 (`sigil/raven_limits.sigil`)**: ADR 0071 決定 2 に規定された各上限値
  - 宛先数最大: 50 件
  - メールアドレス最大長: 254 文字
  - 件名最大長: 256 文字 / 1024 バイト
  - 本文最大容量: 256 KiB
  - 添付ファイル最大数: 5 個 / 単一 256 KiB / 合計 512 KiB
  - 封筒全体上限: 768 KiB
  - 規定 SMTP タイムアウト: 15 秒
- **RFC 5322 / 5321 構文検証器 (`sigil/raven_rfc5322.sigil`)**:
  - CR（0x0D）、LF（0x0A）、NULL（0x00）および制御文字によるヘッダーインジェクションの検知・拒絶（ADR 0024 決定 3 / ADR 0071 決定 3）
  - メールアドレス構文検証（`user@domain`、ドット連続や末尾・先頭ドットの拒否）
  - 件名・カスタムヘッダーの検証
- **メールデータ型・MIME生成 (`sigil/raven_message.sigil`)**:
  - `EmailMessage`、`Attachment` 構造体
  - 封筒全体・各要素の上限超過判定（`validate_email_message`）
  - RFC 5322 / MIME ペイロード生成（text/plain, text/html, multipart/alternative, multipart/mixed）
  - 行頭ピリオドの二重化処理（`dot_stuff`）
- **秘密ファイル読み込み機構 (`sigil/raven_secret.sigil`)**:
  - 安全なパーミッション検査（0600 / 0400 等、group/other のアクセス権が存在しないことを検証）
  - 資格情報の定数時間照合（`matches_password` / `ct_eq`）
  - 秘密情報のログ・エラー漏洩防止（Display 等での非開示）
  - JSON 形式およびコロン区切り形式からの資格情報抽出
- **モック SMTP 状態機械 (`sigil/raven_smtp.sigil`)**:
  - EHLO、STARTTLS、AUTH LOGIN/PLAIN、MAIL FROM、RCPT TO、DATA、QUIT の状態遷移
  - 4xx 一時失敗（Transient）、5xx 恒久失敗（Permanent）の分類
  - コマンド送信前のインジェクション事前遮断
  - スクリプタブルな `MockSmtpServer` および実 TCP クライアント実装

## テストの実行

```bash
# 全体検証（フォーマット・構文検査・評価器・ネイティブ・実TCPループバック試験）
./scripts/check.sh
```
