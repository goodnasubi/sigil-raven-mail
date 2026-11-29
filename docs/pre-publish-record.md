# Raven 第5段の配備前記録（G2）

- 実装者の検証日　2026-11-30（JST）
- 対象版　`2177918afc883573c315d5853e65f99dd7c8faaf`。この記録を追記する直前の実装・試験コミット。
- 対象　レーン E、Raven 第5段。ADR 0071 決定 5・7 の観測適合と、ADR 0020 決定 3 の G2 に沿った実装者検証。別系統レビューの結果は対応 PR で管理する。 [Issue #10](https://github.com/goodnasubi/sigil-raven-mail/issues/10) · [ADR 0071](https://github.com/goodnasubi/sigil/blob/7b34fae86e95624e26fb86a4d3c77a0af54a9de6/docs/decisions/0071-raven-mail.md) · [ADR 0020](https://github.com/goodnasubi/sigil/blob/7b34fae86e95624e26fb86a4d3c77a0af54a9de6/docs/decisions/0020-p1-security-addendum.md)

## 固定した版

| 部品 | コミット SHA |
|---|---|
| Sigil コンパイラ・標準ライブラリ | `7b34fae86e95624e26fb86a4d3c77a0af54a9de6` |
| sigil-db | `9483e36f08c35bfc62b3beeb008a531887506037` |
| sigil-herald-queue | `c02dd0db5c52d3f5fe455d975c9c11d824b4de42` |
| sigil-rune-auth | `1aa36a7b571dd6ef1c211edb9514d6398c7d593d` |
| sigix（HTTP 回帰試験） | `430b484b4f8d35f313a857974f7d1d63ad06cad3` |
| sigil-argus-observe | `113aeed4932d841d752d752e77dc767ed6b4c886` |

## 実装者検証

Linux x86-64 の Codex Cloud 環境で、Rust 1.100.0 と `cargo build --locked --release --bin sigil` でビルドした固定版のコンパイラを使用した。試験入口は Raven の `scripts/check.sh`。HTTP、SMTP、Argus の接続はループバックで実行した。

| 確認項目 | 試験と結果 |
|---|---|
| Argus のログ・メトリクス | 固定版の Argus 受信口で Raven の NDJSON を受領し、保存した受付ログを Argus のクエリ API で取得。受付、中継試行開始、成功、一時失敗による再送予定、恒久失敗を確認。Stage 3 の最終再試行試験では DLQ 移送の観測イベントも確認。 |
| メトリクスの契約 | `raven_send_total`、`raven_retry_total`、`raven_active_workers`、`raven_telemetry_dropped_total` と、`raven_send_duration_seconds` の count・sum・bucket を確認。ラベルは component、送信状態、ヒストグラム境界に限定。 |
| バッファ満杯・収集口の復旧 | 評価器とネイティブで 260 件を投入し、256 件保持・4 件欠落を確認。固定版 Argus が停止中でも SMTP は配信し、収集口の起動後に欠落カウンタを受領。 |
| 漏洩の否定試験 | Argus に送った生 NDJSON と Raven の標準出力・標準エラーを検査。生の宛先、本文、件名、添付名・添付データ、SMTP パスワード（秘密ファイルと SMTP エラー文）、Bearer トークン、送信 ID の非出力と、宛先 SHA-256 の一致を確認。 |
| 最大負荷 | To・Cc・Bcc 合計 50 件と 768 KiB の JSON を同時に適用し、HTTP 202、Herald 経由の配信、SMTP の全 50 宛先と MIME 本文・添付の復元を確認。51 件と 768 KiB + 1 バイトは HTTP 413。第5段の単独実行では HTTP 受付まで 24.85 秒、SMTP 配信まで 28.47 秒。 |
| 遅延配送 | `send_at` を UTC Unix 秒で指定し、Herald に登録した時刻以降に SMTP の宛先コマンドと配送が記録されることを確認。型不正、Herald の 24 時間上限超過、同期送信との併用は HTTP 400。SMTP 451 後は 30 秒以上空けて再試行し、メトリクスを確認。 |

## 既存の制約

- ADR 0071 決定 2 のバウンス履歴・サプレッションリストによる送信抑止は基準版に実装されていない。観測器は `suppressed` イベントとカウンタを扱い、バッファ試験で記録を検証した。実配送のサプレッション経路の検証は、同決定の配送機能が実装された時点で必要となる。
- SMTP の直接 STARTTLS 接続は基準版でフェイルクローズする。配信試験はループバック中継、秘密の否定試験は資格情報を読み込んだ状態で STARTTLS を拒否する中継で行った。
- 外部公開の判断は、ADR 0020 決定 3 の G3 で所有者が行う。
