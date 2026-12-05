# Docker Workbench 起動時間（2026-12-05）

Apple 対応を導入した #328 の first parent `77a137c` と、対応後の `d04a2cb`、今回の Docker ランチャーを比較した。実機は Apple M1 Pro、macOS 26.5.2。すべての試行で一時 HOME を使い、個人の設定や鍵をマウントしていない。測定値とイメージ digest は [実測データ](docker-workbench-2026-12-05.json) に収録した。Ubuntu / amd64 の比較は [Linux の Docker Workbench 計測](../docker-workbench-linux.md) にまとめている。

## 空のストアから最初のコマンドまで

Docker Desktop 4.101.0 上に、同じ arm64 の Docker Engine 29.5.3 を各条件用に起動した。Docker のダウンロード並列数やストレージドライバは変更していない。Mac 上で `make install`、`make start target=workbench engine=docker daemon=n` を実行し、ゲストで Mac の UID、Docker ソケットでのサーバーバージョン取得、Cargo、rustfmt、Vim ディレクトリへの書き込み権限を照合した。計測区間はインストール開始から検証コマンド終了まで。専用デーモンの作成時間は含まない。

移行前は Apple 対応が入る前の最後の公開 Workbench `202643`、移行後は `202648` を使った。`202643` の OCI 設定には Git リビジョンのラベルがないため、測定時のランチャーと配布物の digest を別々に記録した。arm64 の圧縮レイヤー合計は 1,025,474,499 バイトから 859,153,251 バイトに減った。ランチャー、ゲストの初期化、イメージの中身が同時に異なる。配信元は公開 Docker Hub。初回の値にはネットワークの変動と展開時間が含まれる。

| 初期条件 | 移行前 | 移行後 | 短縮率 |
| --- | ---: | ---: | ---: |
| ストアも HOME も空、各1回 | 79.541 秒 | 49.598 秒 | 37.6% |
| イメージあり、新規コンテナと空の HOME、各3回の中央値 | 16.637 秒 | 4.627 秒 | 72.2% |

表の初回は1組の結果。順序を逆にして移行後から取り直すと、同じ digest の空ストアから **229.632 秒**かかった。再試行中の Mac のロードアベレージは 232.29 / 252.20 / 164.31 だった。続くキャッシュあり試行でも通常どおりタグ更新を確認したところ、`202648` の digest が変わった。該当試行を棄却して計測を終えたため、再試行と対になる移行前の値はない。空ストアでの短縮率が安定して再現するか、どの工程が変動の原因だったかは未確定。

再測定にはローカルの Docker デーモン、Docker に共有できる一時ディレクトリ、非 root のホストユーザーが必要。下記のスクリプトは固定 digest の公式 `docker:dind` を privileged で起動し、ループバックの相互 TLS で接続する。古い Workbench が所有者とモードを変更するソケットはこの専用デーモンのもの。各実行の終了時に専用コンテナ・ストレージ・クライアント証明書を片付ける。

```sh
python3 tests/benchmark-docker-first-usable.py --revision 77a137c --tag 202643 \
  --digest sha256:ad14403d69a2526913c0527db794b6e6c620bb74541c669f8ae84ae6fc3f3452 \
  --pin --output /tmp/docker-before.json
python3 tests/benchmark-docker-first-usable.py --revision d04a2cb --tag 202648 \
  --digest sha256:9056787be00dbd6700b36086fa0587d0fc74b8ea93393637f8fe8edad4ca9b44 \
  --pin --output /tmp/docker-after.json
```

`--pin` は当時の公開物を `tag@digest` で指定する。通常のタグ更新を含む測定では `--pin` を外し、測定対象の公開タグとその時点の digest を指定する。検証に合格した各試行を JSON に記録し、全試行の終了は `complete` で確認できる。

## 起動中のコンテナへの再入場

Docker Desktop の通常のデーモン（Engine 29.10.1）と同じ起動済み Workbench を使い、ランチャーだけを入れ替えた。実際の `make target=workbench engine=docker` と `make attach target=workbench engine=docker` で、非 root UID、Docker ソケット、Cargo、Vim 書き込み権限の確認が終了するまでを測定した。移行前の明示的な attach コマンドでは、当時の Makefile が root でコマンドを実行するため、当時の既定のユーザー切り替えスクリプトを呼んでいる。各リビジョン・各操作の最初の1回を除外し、順番を交替した。

| ブロック | 操作 | 移行前 | 変更直前 | 試験版 |
| --- | --- | ---: | ---: | ---: |
| 公開 latest・9組 | make | 2.785 秒 | 0.372 秒 | 0.319 秒 |
| 公開 latest・9組 | attach | 0.271 秒 | 0.351 秒 | 0.280 秒 |
| 公開 latest・12組 | make | 2.335 秒 | 0.244 秒 | 0.204 秒 |
| 公開 latest・12組 | attach | 0.175 秒 | 0.242 秒 | 0.202 秒 |
| 固定イメージ・別試験併走・12組 | make | 3.394 秒 | 0.576 秒 | 0.400 秒 |
| 固定イメージ・別試験併走・12組 | attach | 0.442 秒 | 0.624 秒 | 0.394 秒 |

上の3ブロックは、両ランチャーに同じ一時ワークスペースを明示した。公開 latest の2ブロックでの試験版は、接続と完全一致の名前検索をまとめた `1a3d05f`。通常の Make は両ブロックとも大幅に短縮した。明示的な attach は移行前より9組で約10ミリ秒（3.5%）、12組で約26ミリ秒（14.9%）遅かった。他の VM 試験と同時に取った固定イメージの値はホスト負荷が異なる。こちらの試験版 `1ac8719` では、再入場で使わないビルド処理とソケット処理のモジュール読み込みも遅延した。

ワークディレクトリ指定も省略した最終の12組では、通常の Make が移行前 2.826 秒、変更直前 0.463 秒、試験版 0.309 秒だった。明示的な attach は同じ順に 0.397 秒、0.501 秒、0.362 秒。ゲストは固定した公開 Workbench 1台で、先の Apple 側の受け入れ試験が終了してから測定した。

モジュール読み込みを変更する前後だけを同じゲストで比較した別の12組では、通常の Make が 0.334 → 0.313 秒、attach が 0.323 → 0.316 秒だった。絶対値はホスト負荷や配布レジストリの応答に依存する。

移行前の通常の `make` はゲストが起動済みでも公開レジストリへ pull する。最新ランチャーはそのまま既存ゲストに接続する。今回の変更で、名前付き Docker Workbench の開始・再入場では正確な名前による `docker ps` がデーモンの疎通確認も担う。個別に指定したマウントやソケットの再利用条件はゲストの設定から照合する。

```sh
python3 tests/benchmark-docker-reattach.py --baseline 77a137c --previous d04a2cb \
  --candidate HEAD --pairs 12 --output /tmp/docker-reattach.json
```

再接続試験はホストの Docker ソケットを共有するため、計測済みの公開イメージ2件だけを受け付ける。既定は `202648` の amd64 / arm64 共通 index (`sha256:9056787be00dbd6700b36086fa0587d0fc74b8ea93393637f8fe8edad4ca9b44`)。最終の Mac の12組を再現するには `--image hinoshiba/workbench:latest@sha256:f3dc9bb915f0225b040574a818a0fa5dc81bb28fb196f551b7bc4b15ccf014c2` を指定する。各 Make 呼び出しに digest を渡し、終了時に計測用コンテナを削除する。旧 `202643` のゲストを比較するには、上記の専用デーモンによる初回計測を使う。各ランチャーの Makefile はホストで実行されるため、`--baseline`、`--previous`、`--candidate` には信頼できるリビジョンを指定する。
