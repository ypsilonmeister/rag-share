# 配備・監視の運用記録

## 2026-12-03 の確認結果

| 記録項目 | 観測値 |
| --- | --- |
| 配備ホスト・配置先 | 自宅 Ubuntu（`ubuntu`、`ubuntu.tail55b020.ts.net`、`100.96.175.127`）。配置先は `/home/yuya/home-mcp/rag-share`（git 管理外） |
| 公開 HTTPS オリジン | `https://ubuntu.tail55b020.ts.net`（Tailscale Funnel が `http://127.0.0.1:8790` へプロキシ） |
| 検索サービス | ユーザーユニット `home-mcp-rag-share.service`（`venv/bin/python server.py`）。待受は `127.0.0.1:8790` と `100.96.175.127:8790`。2026-12-03 06:43:55 UTC 起動 |
| 稼働中の pull.py | 2026-11-07 の旧版（8,877 bytes、SHA-256 `a564c8e8653788e03fced483e24d3c689106a71281fe06f48ee31f8796ecb74d`） |
| `rag-share-pull.timer` | `/usr/bin/python3`、`OnCalendar=*:0/30`。最終起動は 2026-12-03 09:00:26 UTC、確認時の次回予定は同日 09:30:00 UTC |
| `home-mcp-rag-share-pull.timer` | `venv/bin/python`、`OnUnitActiveSec=30min`。最終起動は 2026-12-03 09:05:10 UTC、確認時の次回予定は同日 09:35:10 UTC |
| 最終完全成功時刻（UTC） | 未記録（旧版 pull.py のため。新版配備後の初回完全成功で記録する） |
| `corpus/manifest.json` | 133 エントリ、SHA-256 `23c536db30a23b468dfacae9202533936e84aa956a0cd7752d9c010f7ab4ecba`（2026-12-03 09:05 UTC 時点） |
| 検索索引の反映時刻 | 起動時の初回反映は 2026-12-03 06:47:33 UTC |

2026-12-03 に実際の配備先である自宅 Ubuntu 上で確認した。公開 HTTPS 経路では `/.well-known/oauth-protected-resource` と `/.well-known/oauth-authorization-server` が HTTP 200、未認証の `POST /mcp` が Bearer チャレンジ付きの HTTP 401 を返した。両 pull タイマーの直近の実行ログは `PULL DONE files=133 added=0 updated=0 skipped=0 failed=0` だった。稼働中の旧版は `PULL DONE` のみ出力し、`corpus/last-success.json` の生成と `PULL COMPLETE` の出力には未対応。確認時点で本 PR の新版は未配備で、`corpus/last-success.json` は存在しなかった。

配備先で稼働ユニットと直近の実行ログを確認する。

```sh
systemctl --user show home-mcp-rag-share.service -p MainPID -p ExecMainStartTimestamp -p WorkingDirectory
systemctl --user list-timers --all rag-share-pull.timer home-mcp-rag-share-pull.timer
journalctl --user -u home-mcp-rag-share-pull.service -u rag-share-pull.service -g 'PULL (COMPLETE|DONE)' --utc
journalctl --user -u home-mcp-rag-share.service -g 'indexed|watcher reload failed' --utc
```

稼働版は配置ファイルのサイズと SHA-256 を照合する。ログの索引更新時刻と外部 canary の成功時刻を記録する。canary 検索で確認できる範囲は、その文書が公開経路から検索できた時点まで。

## マージ後の配備工程

配備担当との合意に基づき、以下は本 PR のマージ後に配備工程として実施する。

1. 新版 `pull.py` を配備し、初回の完全成功で `corpus/last-success.json` が生成され、UTC 時刻と manifest の SHA-256 が `PULL COMPLETE` にも記録されることを実機で確認する（P1-b）。
2. 鮮度監視タイマー `rag-share-freshness.timer` を実機に設置し、実行結果を確認する（P1-c）。
3. GitHub Actions の Variables／Secrets を設定して公開監視を有効化し、Public MCP monitor を手動実行して、認証済み検索を含む監視の成功を確認する（P1-c）。

これらの完了をもって Issue #27 の残件は解消する。

**配備時の注意**

同じ配置先に対して pull タイマーが 2 本有効になっている。配備時に `rag-share-pull.timer` を停止・無効化し、`venv/bin/python` を使う `home-mcp-rag-share-pull.timer` に一本化する。

## 取り込み鮮度

`pull.py` は取得エラーがなく、世代の manifest 公開処理が完了した時点で、`corpus/last-success.json` に UTC 時刻と manifest の SHA-256 を原子的に記録する。同じ値が `PULL COMPLETE` に出る。仕様上のスキップ（サイズ超過、非対応形式、空など）は許容する。403・404 などの取得エラー時は終了コードが 1 になり、成功記録は進まない。配備前の `PULL DONE` やファイル更新時刻だけから過去の完全成功時刻を確定することはできない。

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

## 埋め込みキャッシュと起動確認

`RAG_SHARE_DIR/index-cache/` にファイルごとの埋め込みを保存する（ディレクトリ 0700、ファイル 0600）。記憶の本文に由来するため、コーパスと同じ扱いにする。

- この機能を配備した直後の初回起動は全件を計算する。途中で落ちても、保存済みのファイルは次回に計算しない。
- 索引を公開するたびに次の 1 行が出る。`reused` はメモリ上の再利用、`cached` はディスクからの読み込み、`embedded` は計算したファイル数。

  ```sh
  journalctl --user -u home-mcp-rag-share.service -g 'index ready|index cache|index reload failed' --utc
  ```

  ```
  index ready: files=… chunks=… reused=… cached=… embedded=… seconds=…
  ```

- 索引の公開に失敗しても `listening` は出て、検索は空の結果を返し得る。復旧の確認は `index ready` の行と、既知の文書が検索できることで行う。
- 2 回目の起動で `embedded=0` になることを確認する。`index cache disabled` や `index cache: not writable` が出る場合は、毎回計算し直している。
- キャッシュはサービス停止中に `index-cache/` を削除すれば、次の起動で作り直される。
- モデルを読まない自動テストは、実モデルの時間とメモリを保証しない。測定は `bench_index.py --baseline <比較元の server.py>` で行う。`MemAvailable` が 3 GB 未満のホストでは実行されない。本番ホストでは実行しない。
