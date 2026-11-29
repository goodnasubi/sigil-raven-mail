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

### 第2段（Issue #4: 送信記録と冪等管理）

- `raven_records.open_records` は専用の sigil-db ディレクトリを開きます。同じディレクトリを再度開くときは同じ 16 バイトの DB ID を使います。別プロセスが保持している場合は `DbError.Busy` が返ります。
- `accept` は第1段のメッセージ検証を行い、確定した新規の `Queued` 記録か、同じキーで確定済みの記録を `Duplicate` として返します。呼び出し元が一意な `mail_id`（英数字と `-`、`_` の 1〜254 バイト）を発行します。キーの省略時には `mail_id` を使います。
- `claim` が `Sending` を確定してから SMTP に進み、`finish` が `Delivered` または `Failed` を確定します。`raven_send.send_recorded_tcp` はこの手順をまとめ、重複依頼には元の記録を返します。SMTP 応答本文は破棄し、SMTP コードを取得できない失敗は `0` で記録します。保存結果が不明なときは DB を開き直して復旧します。配信中に止まった記録は保持期間内の重複送信を抑止します。
- 宛先は To、Cc、Bcc の順に 32 バイトずつの SHA-256 を保存します。冪等キーも SHA-256 に変換します。記録には送信 ID、状態、試行回数、投入・試行・完了の各 Unix 秒、終了理由コードが含まれます。
- 最後の状態更新から14日で期限になります。受付時に期限索引から最大32件を自動で削除します。受付のない期間の保守では、呼び出し元が `purge_expired` を 0 件になるまで実行し、`checkpoint_records` で確定済み WAL を切り詰めます。長時間稼働する場合も WAL の上限に達する前にチェックポイントを実行します。

### 第3段（Issue #6: キュー連携と再試行制御）

- `raven_worker.work_one` は、呼び出し元が `raven.send` 専用に用意した Herald の永続 `QueueStore` から 1 件取得します。投入側は同じストアの `enqueue_job` に JSON バイト列、希望配信までの秒数、再試行設定 `None` を渡します。Herald の既定で最大 3 回再試行します。キューと送信記録は同じ組み合わせで再オープンしてください。SMTP の宛先・認証情報はワーカーの `Relay` 設定から渡します。
- JSON の必須フィールドは `mail_id`、`from`、`subject`、少なくとも 1 件の宛先（`to`、`cc`、`bcc` の文字列配列）、`text_body` または `html_body` です。`idempotency_key`、`reply_to`、`date`、`message_id`、`attachments` は省略できます。添付要素は `name`、`content_type`、`data_base64` の文字列を持ちます。JSON 全体に 768 KiB の上限を適用し、メールの検証に失敗したジョブは再試行せず ACK します。有効な送信 ID を読み出せた場合は失敗を記録します。
- SMTP の 4xx または本文送信前の一時的な通信失敗は `RetryPending` を確定してから、30 秒、60 秒、120 秒と倍増する遅延（最大 1 時間）で NACK します。再試行は同じ Herald ジョブに限ります。SMTP 成功や 5xx は終端状態を確定してから ACK します。本文送信開始後に応答を失った場合、または再起動時に同じジョブが `Sending` のまま再配送された場合は、結果不明（`Failed`、理由コード `0`）として処理し、再送を抑止します。
- Herald は DLQ を元のストア内の `DeadLettered` 状態として保持します。Raven は NACK 後と次回ポーリング時にこの状態を照合します。Herald の TCP v1 はキュー全体の件数だけを公開するため、このワーカーはジョブ単位の状態を参照できる同一プロセス内のストアを使用します。
- 呼び出し元は SMTP 対話全体をカバーするリース時間を指定し、定期的に `work_one` を呼び出します。保存結果が不明な場合は、永続キューと送信記録を開き直してから処理を再開します。

| 使用する段 | 部品 | 固定コミット |
|---|---|---|
| 第1段〜第3段 | Sigil コンパイラと標準ライブラリ | `7b34fae86e95624e26fb86a4d3c77a0af54a9de6` |
| 第2段・第3段 | sigil-db | `9483e36f08c35bfc62b3beeb008a531887506037` |
| 第3段 | sigil-herald-queue | `c02dd0db5c52d3f5fe455d975c9c11d824b4de42` |

## テストの実行

```bash
# 全体検証（フォーマット・構文検査・評価器・ネイティブ・実TCPループバック試験）
./scripts/check.sh
```
