# 配備・監視の運用記録

## 2026-12-02 JST の確認結果

| 記録項目 | 観測値 |
| --- | --- |
| 正式な配備ホスト・公開 HTTPS オリジン・稼働版 | 未特定 |
| pull の最終・次回起動 | 未確認 |
| 最終完全成功時刻（UTC）・manifest の SHA-256 | 未確認 |
| 検索索引の反映時刻 | 未確認 |

調査先 `yuya-ubuntu-vm` ではシステム・ユーザーの双方で rag-share の稼働ユニットや pull の journal を確認できず、既定ポート 8790 の待受はなく、`tailscale funnel status` は `No serve config` だった。GitHub の Deployments と Environments にも記録がなく、統合 PR は本番配備を別工程としていた。確認結果は調査先とリポジトリの範囲に限る。 [Issue #27](https://github.com/ypsilonmeister/rag-share/issues/27) · [統合 PR #26](https://github.com/ypsilonmeister/rag-share/pull/26)

配備先を確認できたら、ホストと TLS 終端、稼働プロセスの起動時刻と版、pull のスケジューラとデータディレクトリを照合して上表を更新する。systemd ユーザー配備の場合は以下の出力を確認する。システム配備の場合は `--user` を外す。

```sh
systemctl --user show rag-share.service -p MainPID -p ExecMainStartTimestamp -p WorkingDirectory
systemctl --user list-timers --all rag-share-pull.timer
journalctl --user -u rag-share-pull.service -g 'PULL (COMPLETE|DONE)' --utc
journalctl --user -u rag-share.service -g 'indexed|watcher reload failed' --utc
```

稼働版は稼働プロセスが読み込んだチェックアウトやコンテナのイメージと照合する。ログの索引更新時刻と外部 canary の成功時刻を記録する。canary 検索で確認できる範囲は、その文書が公開経路から検索できた時点まで。

## 取り込み鮮度

`pull.py` は取得エラーがなく、manifest と pull state の両方の書き込みが終わった時点で、`corpus/last-success.json` に UTC 時刻と manifest の SHA-256 を原子的に記録する。同じ値が `PULL COMPLETE` に出る。仕様上のスキップ（サイズ超過、非対応形式、空など）は許容する。403・404 等でも現行の終了コードが 0 になる場合があるが、成功記録は進まない。配備前の `PULL DONE` やファイル更新時刻だけから過去の完全成功時刻を確定することはできない。

同じ `RAG_SHARE_DIR` を指定して `python monitor.py freshness` を実行する。成功記録がない、時刻が未来または既定の 90 分を超過した、現在の manifest ハッシュが記録と異なる場合に終了コード 1 を返す。90 分は既定の pull 間隔 30 分を前提とした初期値で、周期と処理時間に合わせて `--max-age-minutes` を調整できる。manifest が変わらない部分失敗では、前回の成功時刻からの経過で検知する。

pull と鮮度監視は、同じ `corpus/.pull.lock` を使って更新と読み取りを同期する。鮮度監視は pull の完了を最大 5 分待ち、待機時間を超えるとロックのタイムアウトを報告する。両方の実行ユーザーが同じ corpus ディレクトリに書き込めるようにする。

systemd では `systemd/rag-share-freshness.service` と `.timer` のパスを配備先に合わせてユーザーユニットとして配置し、`systemctl --user daemon-reload` と `systemctl --user enable --now rag-share-freshness.timer` で有効化する。15 分ごとの判定を journal で確認し、通知は配備先の systemd 失敗通知に接続する。コンテナ配備では同じデータボリューム上でこのコマンドを定期実行し、終了コードを監視する。

## 公開経路の監視

共有フォルダに監視専用の文書を置き、固有の検索語でその文書が 1 件目になることを確認する。読み取り専用 MCP の監視専用 Bearer を用意し、運用中のトークンと個別に失効できるようにする。GitHub Actions に以下を設定する。

- Variables の `RAG_SHARE_PUBLIC_BASE` に確認済みの公開 HTTPS オリジン
- Variables の `RAG_SHARE_MONITOR_QUERY` に監視専用の検索語、`RAG_SHARE_MONITOR_FILE_ID` に期待する文書 ID
- Secrets の `RAG_SHARE_MONITOR_TOKEN` に監視専用 Bearer
- Variables の `RAG_SHARE_MONITOR_ENABLED` を `true` に設定するとジョブが有効になる

Public MCP monitor は既定ブランチから毎時 17 分・47 分（UTC）に実行し、手動実行にも対応する。公開 HTTPS 上で OAuth discovery の公開 URL、未認証 MCP の 401 と Bearer チャレンジ、認証済み `memory_search(k=1)` の期待文書 ID を検証する。応答本文とトークンは監視ログに出さず、異常はジョブ失敗として表示する。手動実行で初回結果と通知先を確認する。公開リポジトリでは 60 日間活動がないとスケジュールが無効化される。 [GitHub Actions のスケジュール仕様](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)

同じ環境変数を使って外部ホストから `python monitor.py public` を実行できる。OAuth ログインやトークン発行は discovery と別の経路であり、この監視の対象外。
