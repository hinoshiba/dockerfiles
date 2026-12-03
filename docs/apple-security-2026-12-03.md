# Apple silicon での権限・依存関係の確認（2026-12-03）

Apple M1 Pro、Apple container 1.0.0、Docker Desktop Engine 29.5.3 で確認した。SSH 署名には、Mac 側と Docker daemon 側で別々に作成した使い捨て鍵を使用した。

## Mac 上の Apple container

常用インストールを確認した時点のバージョンは 1.0.0 だった。1.2.0 より前の CLI には、イメージの環境設定を通じてホストの環境変数がゲストに渡る問題がある。新しいイメージを起動する前に、Mac 側の CLI とサービスを更新し、`container system status --format json` で `client.version` と `server.version` を確認する。[Apple のアドバイザリ](https://github.com/apple/container/security/advisories/GHSA-xwgf-4rc5-p4m4)・[公式 1.7.1 配布パッケージ](https://github.com/apple/container/releases/tag/1.7.1)

署名と SHA-256 を確認した 1.7.1 の CLI・サービスを同じ Mac の専用ストアで起動した。`CONTAINER_APP_ROOT` を指定した `make check_health engine=apple` は一致するストアで成功し、別のストアでは拒否した。`apple_rootfs=y` で公開 Workbench から UID 501・Linux 6.18.56 のコマンドが実行でき、終了後に専用ボリュームのリースは残らなかった。既存の SSH agent とログイン後の新しい agent で署名を確認し、明示した接続先と実際の転送元が違うケースは拒否した。Docker への切り替え、Compose、Screen の標準・独自レイアウトも実機で確認した。[SSH の回帰試験](https://github.com/hinoshiba/dockerfiles/pull/527)

公式インストーラーの記録も 1.0.0 だった。この版ではビルドコンテキスト外のファイル・パスの開示、および TCP ポートを公開したときのホスト側のメモリ消費がベンダーの影響範囲に入る。最初の修正版 1.2.0 には別のビルド時の問題があり、ここで確認した一連の問題に対する修正版は 1.6.0 以降。実機試験に使用した 1.7.1 はこの条件を満たす。これらはインストールされた版と適用条件の照合結果であり、過去のアクセスやログの調査は行っていない。[バージョン別の条件と出典](options.md#mac-側の既知アドバイザリを確認する)

### 同じ推奨カーネルでのコールド起動

1.7.1 が指定する Kata 4.3.1 の配布 URL・アーカイブの SHA-256・メンバー名がすべて一致するときは、Kata が公開したカーネル単体の OCI コンポーネントを使う。取得量は 676,287,269 バイトから 22,315,303 バイトへ減った。ランチャーは OCI manifest と layer を検証し、Apple サービスにも展開前に layer の SHA-256 を照合させる。選択したカーネルは両経路とも 30,564,864 バイト、SHA-256 は `98a1005f8cc395e99b85775b9dce2b239190520b102bf549f4225104dcd7f511` だった。未登録の推奨リリースは Apple の標準取得経路を使う。[Kata 4.3.1 の公式配布](https://github.com/kata-containers/kata-containers/releases/tag/4.3.1)

同じ M1 Pro 上で、試行ごとに空の Apple ストア・HOME・設定ディレクトリを作り、下記の公開 Workbench index を固定した。`make test engine=apple target=workbench apple_rootfs=y` の開始から、ゲストで `id -u` と `uname -r` が終了するまでを測った。SSH・GPG・Docker socket の自動共有は無効にし、VM 終了と一時ボリュームの回収も確認した。

| カーネルの取得方法 | 3回の所要時間（秒） | 中央値（秒） |
| --- | --- | --- |
| Apple 推奨アーカイブ全体 | 36.338 / 36.486 / 32.319 | 36.338 |
| 検証済みカーネル単体 | 18.553 / 17.559 / 17.501 | 17.559 |

この Workbench 初回コマンドの中央値は **51.7% 短縮**した。カーネル取得量の削減率は **96.7%**。CLI と全プラグインの初期化が入る Claude・Codex は別の測定条件になる。

### Docker Desktop のホスト側の更新

Docker ソケット経由の疎通試験が通っても、Desktop アプリ自体の修正は別途必要になる。Docker は 4.43.0～4.93.x で Docker Hub のアクセストークンが、4.39.0～4.96.x でサードパーティの API キーや OAuth トークンが、ローカルのログや診断バンドルに残り得ることを公表した。Mac 側で `docker desktop update --check-only` を実行して提供中の修正版を確認できる。以前のログや診断バンドルをすでに共有した場合は、利用した認証先と共有範囲をもとに資格情報への対応を判断する。[Docker Hub 認証の修正](https://docs.docker.com/desktop/release-notes/#4940)・[追加の秘匿処理と既存ログのクリーンアップ](https://docs.docker.com/desktop/release-notes/#4970)

## 使う機能と渡す権限

| 用途 | 選択と影響 |
| --- | --- |
| Apple で 1Password Agent だけで署名 | `make target=workbench engine=apple ssh_files=n ssh_agent="$HOME/Library/Group Containers/2BUA8C4S2C.com.1password/t/agent.sock"`。指定したソケットに接続できない場合は起動を中断する。ホストの SSH 設定・鍵ファイルも共有する場合は `ssh_files=n` を外せる。読み取り専用で共有した秘密鍵はゲストから読み出せる。[1Password のソケット設定](https://www.1password.dev/ssh/get-started) |
| SSH が不要な作業 | `ssh_agent=n ssh_files=n` で Agent 転送と SSH ファイルの自動共有の両方を省く。`mount` と `work_dir` には、作業に渡してよい場所を指定する。 |
| Docker や Compose の子コンテナ | 共有した Docker ソケットで接続先 daemon を操作できる。子からの読み取り専用マウントと、親に渡した daemon の操作権限は独立している。`docker_socket=n` でソケットの自動共有を省ける。 |
| 既存の名前付きゲスト | 別の Agent や daemon を使う場合は `cname` を変える。古い Apple ゲストで明示した Agent を照合できない場合も、新しい名前で起動できる。 |
| 個人データを使わない試験 | 専用の空の HOME を使う。普段の HOME で GnuPG の鍵束・秘密鍵・失効証明書と暗号化した Docker 認証ファイルの自動共有を省くには `gpg_files=n` を指定する。AI の状態には引き続き専用の HOME を使える。 |

## 実機で確認した項目

| 項目 | 観測結果 |
| --- | --- |
| Apple の Agent とファイル | `SSH_AUTH_SOCK` と 1Password と同形式の `IdentityAgent` の別名から、非 root で `ssh-add -T` が成功。許容した Agent と異なる明示指定での再接続を拒否し、元の Agent を指定した接続では再び署名できた。通常の `known_hosts` 更新は Mac に反映され、テスト用のシンボリックリンクとハードリンクは両エンジンで読み取り専用だった。[PR #506](https://github.com/hinoshiba/dockerfiles/pull/506) |
| 再起動・子コンテナ | Apple Workbench の同じ起動への再接続と、停止・再起動を確認。Docker の run/create、Compose、Dev Containers、入れ子の Make を使用し、親子の鍵選択、空白を含むパス、ホストへの書き戻し、読み取り専用 bind、ソケットの所有者・モードを確認した。[PR #506](https://github.com/hinoshiba/dockerfiles/pull/506) |
| Workbench の GnuPG ファイル | ローカルの候補イメージと使い捨て鍵で Apple・Docker の両方から署名と検証、テスト用レジストリ認証ファイルの復号が成功した。`gpg_files=n` を選んだゲストと再起動後のゲストでは GPG の自動共有がなく、SSH agent での署名と子 Docker による共有プロジェクトの読み取りが成功した。通常の Make と `sudo make` から起動する子 Workbench にも設定が引き継がれた。[Issue #520](https://github.com/hinoshiba/dockerfiles/issues/520) |
| 旧イメージからの子 Workbench | #520 の sudo 確認は更新済みの sudoers を入れた候補イメージで実施した。追加検証では、Docker の旧 sudoers で環境変数が消えることを確認した。修正版で新規作成したゲストでは、旧 sudoers の Docker fixture と Apple container 1.7.1 上の公開 Workbench の両方で、通常ユーザーと sudo から実行した子 Make が合成 GPG ファイルの自動共有を省いた。既存の名前付き AI への接続も Docker で確認した。[Issue #534](https://github.com/hinoshiba/dockerfiles/issues/534) |
| Docker の名前付きゲスト | 指定した bind、daemon socket、daemon 側の SSH Agent を再利用時に照合。一致時は署名と子コンテナ起動に成功し、不一致時は拒否した。停止中のゲストは不一致時に停止状態を維持した。[PR #511](https://github.com/hinoshiba/dockerfiles/pull/511) |
| 生成プロジェクト | 4言語の生成プロジェクトをテスト。非 root ユーザーからアクセスできる Agent に補助 GID を追加せず、Desktop 相当のグループ書き込みが必要な場合だけ追加して署名できた。[PR #510](https://github.com/hinoshiba/dockerfiles/pull/510) |
| Docker ソケットの継承 | 候補ポリシーを含む arm64 イメージで Workbench の一般ユーザーと root、Claude と Codex の一般ユーザーを確認。4通りすべてで無効設定の継承と明示的な socket 指定の両方が通った。有効時は実 daemon のバージョンを照会した。[PR #514](https://github.com/hinoshiba/dockerfiles/pull/514) |
| 日常の操作 | 通常の Apple routing、環境変数と Make での Docker 固定、終了コードと仲介プロセスの終了を確認した。`.ai-ignore` のファイル・ディレクトリのマスクは Apple と Docker の両方で有効だった。Screen の標準・カスタム設定で各2回起動した。 |

再実行には `make check` と [Apple の受け入れテスト](apple-acceptance.md) を使う。1Password アプリ本体のロック解除・承認 UI と個人の実鍵は対話確認の対象である。

## 公開イメージのスキャン

Trivy 0.77.0 の脆弱性 DB（2026-12-03 01:13 UTC）を使い、下記 OCI index の linux/arm64 を Apple ストアから書き出して確認した。各イメージの判定は Critical 26件、High 354件だった。再確認には、対象を `container image save --platform linux/arm64` で書き出し、新規ディレクトリへ展開して `trivy image --input <展開先> --scanners vuln --severity CRITICAL,HIGH` を実行する。

| イメージ | 検証した OCI index |
| --- | --- |
| Workbench | `sha256:be7383e7dae41353bdcf60013a0fa0fab77e4dc348a82675ca72c9fa3e841919` |
| Claude/Codex | `sha256:0420c25c7471f098a58ad5e33065c1de48f68f5dabab6d605c24afa6740d5263` |

| 検出対象 | 評価 |
| --- | --- |
| Ubuntu の Critical 26件・High 327件 | すべて開発用カーネルヘッダー `linux-libc-dev` の照合結果だった。ゲストで使用する実行中のカーネルは Apple または Docker が提供するもので、そのバージョン・修正状況は別途評価する。 |
| npm の High 25件 | Node 26.14.0 の候補で同梱 npm の依存を再スキャンし、High 19件まで減少した。残る19件は npm 同梱の `tar`。互換性を保つ上流更新と公開イメージの再スキャンを追跡する。[Issue #512](https://github.com/hinoshiba/dockerfiles/issues/512) |
| Python の High 1件 | pip の SBOM にある setuptools 70.3.0 に一致した。pip に同梱された部分は `pkg_resources` で、アドバイザリの対象である `setuptools.package_index` は現在の Python 環境に見つからなかった。[上流の対象モジュール](https://github.com/pypa/setuptools/security/advisories/GHSA-5rjg-fvgr-3xxf) |
| Compose の High 1件と追加調査 | Go モジュール `x/net` に一致したが、公式 govulncheck のバイナリ解析では対象 HTML パーサーのシンボルは見つからなかった。別途、OpenTelemetry の2件は対象シンボルを確認した。標準 CLI の設定、影響を受ける条件、公式安定版更新後の確認方法を記録した。[Issue #516](https://github.com/hinoshiba/dockerfiles/issues/516) |

ブランチ統合前のコード一式と当時の `origin/master` の履歴717コミットを Gitleaks 8.30.1 の既定ルールでスキャンし、該当は0件だった。

## 修正を含む公開版の受け入れ結果

ビルド元 `3de2b82` の linux/arm64 イメージを公開レジストリから取得した。通常配布と Apple 向け準備済みボリュームの双方を含む最終 index と、実行・スキャンした arm64 manifest を以下に示す。[公開ジョブ](https://github.com/hinoshiba/dockerfiles/actions/runs/47056627404)

| イメージ | 準備済みボリュームを含む index | linux/arm64 manifest |
| --- | --- | --- |
| Workbench | `sha256:5ba6e136dcf17f9b14d8057aaa935d47f2b450750e201d5daf9f761ecb51b96a` | `sha256:f3dc9bb915f0225b040574a818a0fa5dc81bb28fb196f551b7bc4b15ccf014c2` |
| Claude/Codex | `sha256:ad7a73c469673d1bc54129de35bdc01a691ba5fe727e1258af177cd4c1d95682` | `sha256:8f764d5bbc03e878b475086a4df26e8f1b4428dce23901264d2cce1dd13736bb` |

Trivy の同じ DB で比較すると、各イメージの Critical は26件、High は354件から348件に減った。残る内訳はカーネルヘッダーの Critical 26件・High 327件、npm 同梱 tar の High 19件、setuptools と Compose の x/net 各1件。全重要度のシークレットスキャンでは、どちらのイメージでも検出は0件だった。[npm の照合結果](https://github.com/hinoshiba/dockerfiles/issues/512#issuecomment-7371657188)・[Compose の追跡](https://github.com/hinoshiba/dockerfiles/issues/516)

この公開 Workbench と AI イメージで `tests/apple_runtime_smoke.py` を実行し、使い捨て SSH 鍵での署名、SSH ファイルの権限、Docker Desktop の子コンテナ・Compose とマウントを確認した。Screen 内の Vim で日本語のツリーを表示した PTY を、署名済み iTerm2 3.7.9 で描画した。91×28 と 40×24 の両方で、再描画の前後の画素差は GPU・旧レンダラーともに0だった。[描画結果](benchmarks/apple-security-2026-12-03/final-iterm.json)

標準・独自の Screen 設定で新規起動と再起動を各16組、合計64回実行し、全回で成功した。別途、文字セルを調べた36条件で差分は0だった。Screen の上下・左右分割では、右寄りのカーソル位置を挿入・入力・他ペインの出力・シェル出力など計12点で期待座標と照合した。[64回の起動記録](benchmarks/apple-security-2026-12-03/screen-restarts.json)

### 空のストアと HOME から両方の CLI を使うまで

Mac 上の通常の Make コマンドから、当日 npm の latest だった Codex 0.173.0 と Claude Code 2.1.335 の両方を起動した。毎回新しい Apple ストアと HOME を作り、4プラグインのオフライン検査と試行後のサービス停止・ストア削除を確認した。プラグインは `cc@sendbird`、`codex@openai-codex`、`security-guidance@claude-plugins-official`、`ecc@dockerfiles-ecc`。表は各3回の中央値で、どちらの列も Make 開始からの経過時間を示す。

| 最終公開イメージの起動順 | 両方のコマンドが終了 | 4プラグインの検査が終了 |
| --- | ---: | ---: |
| Codex → Claude | 40.904秒 | 41.437秒 |
| Claude → Codex | 38.155秒 | 38.652秒 |

試行ごとの秒数、実行したバージョン、各プラグインの識別情報、使用したディスクの SHA-256 を保存した。[Codex から起動した3回](benchmarks/apple-security-2026-12-03/published-codex.json)・[Claude から起動した3回](benchmarks/apple-security-2026-12-03/published-claude.json)

カーネル取得方法だけを変え、同じ従来の AI index `0420c25c…` を使った別の比較では、両コマンド完了の中央値が Codex 先行で 57.259 → 38.463秒（32.8%短縮）、Claude 先行で 54.832 → 39.653秒（27.7%短縮）だった。この条件では AI の50%短縮目標が残っている。`python3 tests/compare-cold-ai.py --old full-kata --new component <結果JSON>` で再集計できる。[Codex 先行の比較](benchmarks/apple-security-2026-12-03/kata-431-ai-codex.json)・[Claude 先行の比較](benchmarks/apple-security-2026-12-03/kata-431-ai-claude.json)・[残る起動コストの追跡](https://github.com/hinoshiba/dockerfiles/issues/487)

## 公開 arm64 イメージの継続スキャン

GitHub Actions の「Public image security」は毎週月曜 05:23 UTC と手動実行時に、Docker Hub の `hinoshiba/workbench:latest` と `hinoshiba/claude-codex:latest` を匿名で検査する。公開 index から Linux arm64 の manifest を一意に選び、digest で固定して Trivy 0.77.0 を実行する。レポートを採用する前に、Trivy が調べた config digest と OS・CPU が OCI メタデータと一致することを確認する。[ワークフロー](../.github/workflows/public_image_security.yml)

公開前は Linux の amd64 と arm64、週次検査では arm64 のイメージ設定を確認します。環境変数は `名前=値` の形式で、空の値や値中の `=` は有効です。設定の省略、`null`、空の配列も利用できます。古い Apple CLI がホスト環境から値を補う名前単独のエントリを検出すると、公開またはスキャンを中断します。診断にはイメージの環境変数名と値を含めません。[OCI イメージ設定仕様](https://github.com/opencontainers/image-spec/blob/v1.1.1/config.md#properties)・[Apple のアドバイザリ](https://github.com/apple/container/security/advisories/GHSA-xwgf-4rc5-p4m4)

ローカルでは同じバージョンの Trivy を PATH に置き、次のコマンドを実行する。別の実行ファイルや DB キャッシュは `--trivy` と `--cache-dir` で指定できる。

```sh
python3 scripts/check_public_image.py workbench
python3 scripts/check_public_image.py claude-codex
```

HIGH・CRITICAL の新規指摘または昇格、および全重大度の秘密検出で検査を失敗させる。ファイルシステムとイメージ設定を検査し、秘密検出の出力はルール ID と件数に限定する。Trivy の解析結果キャッシュはメモリに置く。Actions のジョブサマリーには全 HIGH・CRITICAL のパッケージ、場所、アドバイザリ、インストール版と修正版、前回の基準から消えた指摘と新しく修正版が提示された指摘を記載する。場所は Trivy の対象とパッケージのパスを使う。個別パスがなければ OS パッケージデータベース、言語グループ、実行ファイルなど Trivy の対象単位で照合する。

検出件数を比較する前に、OS パッケージ、イメージにインストールされた npm と pip、Docker Compose CLI プラグインの Go モジュールがスキャン結果に含まれることを確認する。欠けている場合はその対象名を表示してジョブを終了する。すべての対象を確認できた場合は、脆弱性がゼロの結果や、更新で解消した指摘を通常どおり報告する。

初期の基準は上記の両イメージを 2026-12-03 01:13 UTC 更新の DB で測定した結果で、各 Critical 26件・High 348件・秘密0件だった。各画像の計測済み manifest digest は基準ファイルに含まれる。基準を更新するときは新しい場所・ID・重大度と修正可能性を個別に確認し、その画像の実測結果だけを登録する。開発用ヘッダー、npm、Compose の適用条件は上の実機評価と追跡 Issue を参照。[基準ファイル](public-image-findings.json)・[npm の追跡](https://github.com/hinoshiba/dockerfiles/issues/512)・[Compose の追跡](https://github.com/hinoshiba/dockerfiles/issues/516)

## 名前付きセッションと配布版の最終確認

ビルド元 `6944b64` の公式配布について、両アーキテクチャのビルド、昇格、Apple 準備済みボリュームの公開が成功した。Mac に取得した AI イメージの一般ユーザー用スクリプトと、起動・再接続で共用する `ai-session.sh` の SHA-256 は当該コミットのソースと一致した。後者は `ac423b167b335d0e04e65c8fce4636dad5969f7a75198b2cdbd9676eeae91ee7`。[公式の公開記録](https://github.com/hinoshiba/dockerfiles/actions/runs/47087599358)

| イメージ | Apple 用ディスクを含む最終 index | 動作確認した linux/arm64 manifest |
| --- | --- | --- |
| Workbench | `sha256:e809714797cacea913a29e569c86028c918bf3a8277361a40df102860e9705c4` | `sha256:5652ba441baa16fb60e6c9dac9d01a667e3e76359d19735e881b89733f58d58d` |
| Claude/Codex | `sha256:a4ca0b9a381318a25ee1e769453ae57898db8cccc95e8122f5d203aab641e00f` | `sha256:beef48e41b6bf8854d3a1249155c63977bfd231a3c2708c3ce72f97933d1e6e7` |

Apple と Docker で Claude と Codex の名前付きセッションをそれぞれ起動した。4通りとも `make attach` が一般ユーザーの UID・HOME・作業ディレクトリ・CLI の PATH と空白を含む引数を引き継いだ。別々の使い捨て鍵で、選択した Agent でのみ署名できることを確認した。通常の作業場所とは別に渡したマウントを読めて、Docker サーバーも応答した。Docker ソケット、daemon 側の SSH ソケット、追加マウントを個別に変えた計12回は、ゲスト内でコマンドを実行する前に拒否された。その直後に元の指定で再接続でき、明示した `root=y` では UID 0 になった。[起動ユーザーの修正](https://github.com/hinoshiba/dockerfiles/pull/556)・[実機受け入れ手順](apple-acceptance.md)

この試験で Docker Desktop が `/var/run/docker.sock` を作成時と実効マウントの両方で `/run/host-services/docker.proxy.sock` と報告するケースが見つかった。元の指定を検証できず正当な再接続も拒否していた。修正版では2通りの Docker セッションが実際にこの変換を受け、同一指定での再接続と別指定の拒否が両立した。以前に作ったコンテナで元のパスを区別できない場合は、新しい `cname` で起動する。[Docker Desktop への対応](https://github.com/hinoshiba/dockerfiles/pull/577)

生成プロジェクト向け SSH 修正を含む Workbench（ビルド元 `bab9a09`、arm64 manifest `sha256:b2f32f136ba61f3a652ee218a603d34e1931cdaf61d3483e5e6418a2022428c2`）を両エンジンに取得し、上記の公開 AI と組み合わせて `tests/apple_runtime_smoke.py` 全体が成功した。Apple Workbench → Docker の読み書き・読み取り専用マウント、Compose、Dev Containers、生成プロジェクト、入れ子の Make を実行した。生成プロジェクトでは通常の Agent 転送を使いながら、Git 接続先ごとの `IdentityAgent none` や別の設定も維持できる。既存プロジェクトには生成済み Makefile の更新が必要。Claude ランチャーの既定は後続のホスト側修正で `claude` となり、利用者・管理者が設定した権限モードが有効になる。[Workbench の公開記録](https://github.com/hinoshiba/dockerfiles/actions/runs/47093089555)・[SSH の実機検証](https://github.com/hinoshiba/dockerfiles/pull/575#issuecomment-7376156743)・[Claude 既定コマンド](https://github.com/hinoshiba/dockerfiles/pull/579)

公開イメージの検査では Ubuntu に加え、npm・pip・Compose のパッケージ一覧がそろっていることを確認する。修正済みの検査を配布後に実行し、両ジョブが成功した。PR のマージ前には `python3 scripts/checked_pr_head.py <PR番号> --reviewed-head <SHA>` で、実際の macOS・Ubuntu の実行結果とビルド計画を照合できる。PR #556 の初回では macOS ランナーのキャンセルを通常の CLI 判定で見落としてマージした。同一 SHA の再実行と統合後の実行は成功し、新しいチェックは最初の証跡を拒否した。[配布後のスキャン](https://github.com/hinoshiba/dockerfiles/actions/runs/47092482804)・[macOS の再実行](https://github.com/hinoshiba/dockerfiles/actions/runs/47082609233/attempts/2)・[チェックの導入](https://github.com/hinoshiba/dockerfiles/pull/570)

### 両 CLI と4プラグインを空の環境から使うまで

`6944b64` の AI 配布版でも、各回空の Apple ストアと HOME から通常のフォアグラウンド起動を行い、Codex 0.173.0 と Claude Code 2.1.335 の完了、4プラグインのオフライン操作を確認した。次の時間は Make 起動から各条件を満たすまでの3回の中央値。レジストリ検査用のメタデータのみテスト側で再利用し、製品側のキャッシュは毎回空にした。[Codex 先行の実測](benchmarks/apple-security-2026-12-03/integrated-6944b64-codex.json)・[Claude 先行の実測](benchmarks/apple-security-2026-12-03/integrated-6944b64-claude.json)

| 起動順 | 両 CLI のコマンドが終了 | 4プラグインの検査が終了 |
| --- | ---: | ---: |
| Codex → Claude | 40.175秒 | 40.680秒 |
| Claude → Codex | 39.512秒 | 40.013秒 |

以前のリリースの arm64 manifest `8f764d5b…` に固定し、通常 OCI で起動する公開直後の状態と、準備済みディスクを選ぶ状態を比較した別実験では、両方のコマンド完了が Codex 先行で 75.397 → 38.616秒、Claude 先行で 72.195 → 38.722秒だった。準備済みディスクをすでに使っている状態からさらに50%短縮する目標は継続している。[Codex 先行の実測](benchmarks/apple-security-2026-12-03/release-window-codex.json)・[Claude 先行の実測](benchmarks/apple-security-2026-12-03/release-window-claude.json)・[配布方式だけを比較した12試行](https://github.com/hinoshiba/dockerfiles/pull/564)・[残る起動時間](https://github.com/hinoshiba/dockerfiles/issues/487)

## 常用環境に戻す前の確認

Apple container の既定レジストリを専用のローカルレジストリへ切り替え、短縮名の `make target=codex` がそこに置いたイメージを実行することを確認した。実効設定を確認できるまで公開メタデータを先読みしない。レジストリを変更した後の `make clean` でも、同名の別レジストリのイメージやキャッシュを取り違えないよう修正した。通常の Docker Hub 設定とレジストリを明示する使い方も回帰試験に含む。Mac 全体の npm 設定でレジストリや CA を選ぶ環境では、ホストの公開 npm 先行取得を省き、通常のインストール経路を使う。[起動と実機確認](https://github.com/hinoshiba/dockerfiles/pull/584#issuecomment-7377302835)・[指定したレジストリのクリーンアップ](https://github.com/hinoshiba/dockerfiles/pull/591)・[npm 設定の試験](https://github.com/hinoshiba/dockerfiles/pull/595)

公開 arm64 の Workbench と Claude/Codex を別々に取得し、Trivy 0.77.0 の脆弱性 DB（12月3日 01:13 UTC）で再スキャンした。両方とも Critical 26件・High 348件で、保存済みの基準から新規・昇格は0件。OS、npm、pip、Compose の4種類のパッケージ一覧を照合し、ファイルとイメージ設定の全重大度の秘密検出は0件だった。Critical 26件と High 327件の対象は開発用ヘッダーで、ゲストが動かしたカーネルの判定は含まない。npm に同梱された `tar` 19件と Compose の上流修正を引き続き追跡している。[検査対象の digest と内訳](benchmarks/apple-security-2026-12-03/final-public-scans.json)・[同日の CI](https://github.com/hinoshiba/dockerfiles/actions/runs/47098027862)・[npm](https://github.com/hinoshiba/dockerfiles/issues/512)・[Compose](https://github.com/hinoshiba/dockerfiles/issues/516)

常用 Mac で `make check-mac-security` を実行すると Apple CLI と公式インストール記録は 1.0.0、Docker Desktop は 4.79.0 だった。選択したアドバイザリでは Apple の4件、Docker Desktop の2件がこれらの版に該当する。Apple は 1.6.0 以降、Docker Desktop は 4.97.0 以降で今回の対象が修正される。Apple は署名済み 1.7.1 を専用ストアで検証した。1Password 8.12.46 の標準ソケットとホーム側の別名はどちらも待受しておらず、ログイン時の SSH Agent は待受していた。独立した一時鍵の署名を実機で確認し、1Password アプリによる本人承認の手順を残した。[Mac の検査結果](https://github.com/hinoshiba/dockerfiles/pull/587#issuecomment-7377274154)・[1Password の受け入れ手順](apple-acceptance.md)

準備済みディスクがまだない期間の Claude/Codex は、以前の公開 index `fee62149…` と arm64 manifest `8f764d5b…` を対照と候補の両方に固定して測定した。設定を指定しない新品のストアでは、通常 OCI pull と同時に検証付きの npm・プラグイン取得を始められる。最終候補と直前の master を交互に比較すると、両コマンド完了は Codex 先行で 72.697→69.289秒、Claude 先行で 71.794→62.901秒だった（各順序1組）。プラグインのオフライン操作も4回すべてで成功した。2秒間隔でサンプルしたテストプロセスと子プロセスの RSS は候補で約81〜84 MiB 増えた。VM や launchd はこの値に含まれず、Codex 先行の対照では最初の約16秒の観測が欠けている。[全試行と測定範囲](https://github.com/hinoshiba/dockerfiles/issues/487#issuecomment-7377608652)

Workbench の通常 OCI 経路では、公式の arm64 イメージの取得を同時3本から6本にすると、空のストアと HOME から Cargo と rustfmt を確認するまでの中央値が 55.013→49.368秒（10.3%短縮）だった。起動順を入れ替えた6組のうち4組で短縮した。別試験では zstd により30層の転送量が 859,098,300→752,792,457 バイトになったが、1.7.1 のローカル配布元（loopback）で帯域制限なしの初回中央値は 19.406→27.129秒（各3回）に延びた。同じ配布元を 200 Mbps に制限した中央値は 59.750→55.528秒（各2回）だった。全レイヤーの展開後の内容を照合し、配布形式は gzip を維持した。[通常 Make の同時取得比較](https://github.com/hinoshiba/dockerfiles/pull/581)・[圧縮形式の比較](benchmarks/workbench-oci-zstd.json)

名前付きの Claude/Codex で別のプロジェクトを明示した場合は、Apple と Docker の両方でゲストのコマンドを実行する前に拒否する。元のプロジェクトに再接続できること、一般ユーザーと明示 root の作業ディレクトリ、正しい SSH Agent の署名を、両 CLI と両エンジンの4セッションで確認した。作業ディレクトリの指定を省いた再接続は、起動時のプロジェクトを使う。[PR と実機結果](https://github.com/hinoshiba/dockerfiles/pull/590#issuecomment-7377866925)

独自レジストリの修正を取り込んだランチャー `bd112260` で、公開 AI index `a4ca0b9a…` の通常の準備済みディスク経路を再測定した。Mac のイメージストアとユーザー HOME は試行ごとに新規作成した。Codex 0.173.0 と Claude Code 2.1.335 の両コマンド、4プラグイン、終了後にストアを回収できたことを全6試行で確認した。所要時間は通常の `make` 開始からの中央値。

| 起動順（各3回） | 両コマンドの終了 | 4プラグインの検査終了 |
| --- | ---: | ---: |
| Codex → Claude | 39.477秒 | 39.952秒 |
| Claude → Codex | 39.498秒 | 39.992秒 |

Codex 先行では1回が両コマンド 50.726秒で、全6回の範囲は 38.786〜50.726秒だった。従来の通常 OCI 経路との比較に対し、準備済みディスク利用時からの追加50%短縮は未達。[Codex 先行](benchmarks/apple-security-2026-12-03/final-prepared-codex.json)・[Claude 先行](benchmarks/apple-security-2026-12-03/final-prepared-claude.json)・[性能目標](https://github.com/hinoshiba/dockerfiles/issues/487)

マシン全体の npm 設定に対応した master `3541b4b` でも空の状態から各順序をもう1回確認した。両 CLI の終了と4プラグインの検査終了は、Codex 先行が 39.230秒・39.742秒、Claude 先行が 39.071秒・39.568秒だった。統合版の Mac 受け入れ試験では、別々の使い捨て鍵での署名、Apple Workbench からの子 Docker・Compose・Dev Containers、読み取り専用マウント、名前付きゲストの再起動・再接続が成功した。Mac の単体テスト559件のうちローカルの実行環境によってスキップした3件は、ネットワークを無効にした公開 arm64 Workbench で個別に全件成功した。Gitleaks 8.30.1 は検証コミット `18af479` の追跡ファイルおよび到達できた1,141コミットで検出0件だった。[追加の2試行](benchmarks/apple-security-2026-12-03/merged-3541b4b-ai.json)・[検証 PR](https://github.com/hinoshiba/dockerfiles/pull/596)

Docker 互換の自動振り分けでは、イメージ全体の index と実行する arm64 manifest の両方を照合する。イメージの同一性を確定できないときは通常の Docker を使う。公式 Alpine 3.22 では Docker が index のみを記録している構成でも一致を確認し、Apple 側でネットワークなし・読み取り専用の子が終了コード0でコマンドを実行した。通常の Workbench から Docker に固定したい場合は `make target=workbench docker_backend=docker` を使える。[互換性と検証結果](https://github.com/hinoshiba/dockerfiles/pull/597)
