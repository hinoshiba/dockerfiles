# Mac で継続して確認する利用要件

起動方法、共有ファイル、イメージ、CI を変更するときは、先に Issue に対象コマンド・現在の挙動・改善したいコストの単位を記録します。PR には、同じ入力での変更前後の数値、実行したテスト、利用者が確認する項目を記載します。ローカルイメージには検証用のタグを使い、切り戻しは対応する checkout と以前のイメージタグを組み合わせます。

今回の公開版での所要時間、各プラグイン・Screen の検証と既知の制約を実機報告にまとめています。[2026 年 12 月 2 日の結果](apple-optimization-2026-12-02.md)

SSH・Docker の権限境界と公開 arm64 イメージの依存関係は、[2026年12月3日のセキュリティ確認](apple-security-2026-12-03.md) に記録しています。

## 回帰テスト

| 利用要件 | 実行するテストと合格条件 |
| --- | --- |
| Make の互換性 | `make check` の launcher テストで build・pull・test・start・attach・stop、名前・タグ、root、TTY、終了コード、ポートの loopback 公開を確認。workbench の `cmd` は Bash として、Claude/Codex の `ARGS` は引用符とドル記号を保った引数として届く |
| Apple workbench → Docker | `make check-apple` で一般ユーザーの UID と sudo、Docker サーバー疎通、`docker compose run`、`devcontainer up/exec`、内側の `make test engine=docker` を実行。スペースを含む共有パスに書いたファイルが Mac に戻る。Make 経由で作成したファイルはホストの利用者が所有する |
| 名前付き Claude・Codex の再接続 | Apple と Docker で `cname` を付けて起動し、別の端末から同じ `docker_socket`・`docker_ssh_agent`・`mount` を指定して `make attach`。テスト鍵による `ssh-add -T` と `docker version` が成功する。3項目を一つずつ別の値にするとコマンド実行前に拒否し、元の設定で再接続できる |
| 保持した workbench の再起動 | 一般ユーザーのまま Docker サーバーのバージョンを取得し、標準と `IdentityAgent` の両方から署名する。同じ VM への再接続と、停止・再起動でブート ID が変わった後に同じ操作を繰り返し、Mac 側ソケットの所有者とモードを照合する |
| Docker 子への bind mount | `tests/apple_runtime_smoke.py --image <Apple の Workbench> --docker-image <Docker の Workbench>` で、親と子に別々の使い捨て Agent を用意する。子の `docker run`、`docker create`、Compose と生成プロジェクトで選んだ鍵だけが署名できること、子から Docker API が応答すること、共有パスの読み書きと読み取り専用指定を確認する |
| SSH・1Password | 実機テストは使い捨ての鍵と Agent で、Apple の `SSH_AUTH_SOCK` と OpenSSH の `IdentityAgent` 用の別名から署名・検証する。Docker Desktop のブリッジは別経路。実際に利用者の鍵が選ばれることは下記の対話確認で検証する |
| SSH ファイルの共有を省いた起動 | `ssh_files=n` でゲストからホストの SSH 設定・鍵の代用ファイル・既知ホスト記録が見えず、転送した Agent で署名・検証できる。子 workbench でも同じ設定を引き継ぐ |
| ファイル共有 | Downloads と SSH 設定への書き込みは失敗し、known_hosts の追記と work の編集は Mac に残る。Git の初期設定を一般ユーザーで読み出せる。AI 初期化は既存のキャッシュファイルの所有者を維持する |
| AI のファイルマスク | 両エンジンの実機テストで、ファイル・ディレクトリ・別名経由のマスク、通常ファイルへの書き込み、終了後の一時ファイル削除を確認する |
| Docker 認証設定 | `make check` でダミーの復号コマンドを使用。初回の並行起動、復号失敗後の再試行、既存設定、外部の `DOCKER_CONFIG` と JSON のモード 0600 を確認する |
| 日常コマンドと言語環境 | 既存の `tests/workbench-image-smoke.sh` と `tests/composite-image-smoke.sh` で Git・Vim・screen・Docker・devcontainer、Python 拡張、Rust/Go/C++ のコンパイル、Node、locale を確認する。CI は該当イメージをビルドしてから実行する |
| workbench での通常の `docker` 呼び出し | 登録されたオフライン実行を Apple に振り分け、Docker の指定やソケット・自動振り分けの無効化を尊重する。[コマンドと実機試験](../tests/workbench-routing-smoke.py) |
| 準備済み EXT4 での共有と分離 | `apple_rootfs=y` で SSH 署名、Docker ソケット、読み取り専用・書き込み共有、ファイルマスク、同時起動した 2 つのルートの分離と後片付けを確認する。[実機試験](../tests/apple_prepared_root_smoke.py)・[実行コマンド](options.md) |
| 空の Apple ストアと HOME からの起動 | workbench の Cargo と rustfmt、AI の最初の CLI と続けてもう一方の CLI・プラグインが使えるまでを、新しいサービスと VM で確認する。[計測コマンドと結果](apple-cold-first-command.md) |
| Claude / Codex のローカル MCP | 使い捨て HOME に stdio サーバーを登録し、Claude と Codex の両方でツールを発見する。Codex は app-server の `mcpServerStatus/list` でツール名も照合し、両 CLI で登録解除を確認する。[実機テスト](../tests/ai-mcp-smoke.py) |

2026年12月2日に Apple M1 Pro、macOS 26.5.2、Apple container 1.0.0 で公開 `202648` を検証しました。通常の Workbench から Docker Compose と Dev Container を起動し、一時鍵で SSH 署名を確認しました。準備済みの Workbench と AI の両方でソケット、マウント、同時起動時のルート分離を確認しました。Screen の標準・独自構成で切断・再接続・終了が成功し、Vim の端末グリッドは 36 ケース 758 行で期待値と一致しました。署名済み iTerm2 3.7.9 で 91×28 の同じ端末出力を再生し、再描画前後で異なるピクセル数は Metal と従来レンダラーの両方で 0 でした。[対象イメージと結果](benchmarks/public-apple-acceptance-2026-12-02.json)

MCP を個別に確認するには、Apple 側に AI イメージがある状態で次を実行します。両 CLI の起動後にネットワークソケットの作成を制限し、ローカルの標準入出力だけで接続・ツール列挙を確認します。試験はモデル API を呼び出しません。[MCP の初期化手順](https://modelcontextprotocol.io/specification/2025-06-18/basic/lifecycle)・[ツール列挙](https://modelcontextprotocol.io/specification/2025-06-18/server/tools)

```sh
python3 tests/ai-mcp-smoke.py --image hinoshiba/claude-codex:202648
```

準備済みディスクを再利用する際のタグ更新・digest 確認、および保持済み AI プロファイルでの再起動は、[ウォーム起動の再現手順](apple-warm-delivery.md)で確認できます。

### Apple silicon での実行

`make check` はエンジンなしで実行できます。`make check-apple` には起動済みの Apple container とローカルの Docker daemon、各エンジンにロードしたイメージが必要です。workbench は検証する checkout の entrypoint を含むものを選んでください。Docker Hub への公開前はローカルの候補タグを指定できます。

```sh
make check
container image pull alpine:3.22
docker pull alpine:3.20
make check-apple APPLE_WORKBENCH_IMAGE=hinoshiba/workbench:latest
```

Apple 側と Docker 側の両方に候補の workbench を用意した場合、直接起動した Docker workbench のソケット権限も確認できます。この経路では Docker 側にも使い捨て Agent を用意し、内側の workbench から別の鍵で署名・検証します。

```sh
make build target=workbench engine=apple creater=localhost/acceptance tag=candidate nocache=n
container image save --platform linux/arm64 localhost/acceptance/workbench:candidate | docker load
make build target=claude-codex engine=apple creater=localhost/acceptance tag=candidate nocache=n
container image save --platform linux/arm64 localhost/acceptance/claude-codex:candidate | docker load
make check-apple APPLE_WORKBENCH_IMAGE=localhost/acceptance/workbench:candidate \
    APPLE_AI_IMAGE=localhost/acceptance/claude-codex:candidate \
    DOCKER_AI_IMAGE=localhost/acceptance/claude-codex:candidate \
    DOCKER_WORKBENCH_IMAGE=localhost/acceptance/workbench:candidate
```

`APPLE_AI_IMAGE` と `DOCKER_AI_IMAGE` を両方指定すると、各エンジンの Claude と Codex を新しい名前で起動します。同じ一般ユーザー・HOME・作業ディレクトリで再接続し、指定した Agent で署名できること、他方の Agent の鍵では署名できないこと、Docker サーバーが応答することを確認します。再接続時に Docker ソケット・daemon 側の SSH Agent・追加マウントを個別に変更すると、コマンド実行前に拒否され、元のセッションに戻れます。`root=y` も個別に確認します。

SSH ファイル、SSH Agent、Docker API の自動共有は個別に指定できます。`ssh_files=n docker_socket=n` なら SSH Agent で署名でき、Mac の SSH 鍵ファイルと Docker ソケットの共有を省けます。Agent も不要な場合は `ssh_agent=n` を加えます。既存の権限設定を変えて試すときは、新しい `cname` を使うと普段の workbench を維持できます。

`ssh_files=n` はランチャーが自動で追加する SSH 共有に適用します。SSH ディレクトリを含む親を作業ディレクトリや明示的なマウントに選ぶと、その共有経由で同じファイルを読めます。Docker API を渡したコンテナは、その daemon が許可する別の bind mount を要求できます。[Docker の bind mount](https://docs.docker.com/engine/storage/bind-mounts/)

Docker バックエンドでは、作業ユーザーがグループ経由でソケットを利用する場合があります。Docker Desktop の SSH ブリッジで GID 0 が必要な場合、その補助グループはコンテナから読めるファイルにも適用されます。Docker CLI が接続する daemon と Agent ブリッジの組み合わせを確認してください。[Docker Desktop の SSH Agent 転送](https://docs.docker.com/desktop/features/networking/networking-how-tos/#ssh-agent-forwarding)

プロジェクトの `.claude-build` と `.codex-build` は、既定でコンテナ内の root が起動時に実行します。初めて開く checkout では、例えば `make target=claude ai_build=n ssh_files=n ssh_agent=n docker_socket=n` でプロジェクトの起動フックを省き、Claude Code の設定に従う権限モードで起動できます。作業フォルダと AI の永続設定はこの指定でも読み書きできます。

新規の共有キャッシュは 0700、`.claude.json` は 0600 で作ります。以前から使っている Mac では `stat -f '%Sp %N' ~/.shared_ai_cache ~/.shared_ai_cache/.claude.json` で現在のモードを確認できます。本人だけが使用する実ディレクトリ・ファイルであれば、`chmod 700 ~/.shared_ai_cache` と `chmod 600 ~/.shared_ai_cache/.claude.json` で同じ設定にできます。

### 1Password の対話確認

1Password にだけ保存したテスト鍵の**公開鍵**を `~/work/agent-check.pub` に置きます。次の2つを Mac の同じシェルから実行します。いずれも 1Password の標準ソケットを明示します。`ssh-add -T` は対応する鍵で署名・検証し、成功すると終了コード 0 を返します。[1Password の macOS ソケット](https://www.1password.dev/ssh/agent/compatibility)・[OpenSSH ssh-add](https://man.openbsd.org/ssh-add.1)

```sh
onepassword_agent="$HOME/Library/Group Containers/2BUA8C4S2C.com.1password/t/agent.sock"

# Mac から 1Password に直接署名を要求
SSH_AUTH_SOCK="$onepassword_agent" ssh-add -T "$HOME/work/agent-check.pub"

# Apple ゲストから同じ鍵で署名。接続先の Agent が起動していない場合は失敗する
make test target=workbench engine=apple ssh_agent="$onepassword_agent" \
    ssh_files=n gpg_files=n docker_socket=n cmd='ssh-add -T "$HOME/work/agent-check.pub"'
```

Docker Desktop 経由も調べる場合は、Mac から新しい名前付き Workbench を開きます。こちらの起動では Docker ソケットを共有します。

```sh
make target=workbench engine=apple cname=agent-check-1p \
    ssh_agent="$onepassword_agent" ssh_files=n gpg_files=n
```

その Workbench 内で Docker ゲストから同じ公開鍵を検査します。

```sh
make -C "$PATH_DOCKERFILES" test target=workbench engine=docker \
    cmd='ssh-add -T "$HOME/work/agent-check.pub"'
```

Docker の子は Docker daemon 側の Agent を使います。合格条件は、期待する鍵の署名成功と、承認が必要な設定では 1Password で該当要求を確認できることです。拒否後の失敗、ロック解除後の成功、再接続後の署名も確認します。Issue には経路と成否だけを記録します。

## Issue #331 の計測方法

基準コミットは `6091864` です。次のコマンドは、同じ Mac 上の候補 checkout から実行します。ベンチマーク用ホームとファイルは一時ディレクトリに作成されます。

```sh
baseline=$(mktemp -d)
git archive 6091864 | tar -x -C "$baseline"
python3 tests/benchmark-launch.py --checkout "$baseline"
python3 tests/benchmark-launch.py
python3 tests/benchmark-runtime.py "$baseline" --engine docker
python3 tests/benchmark-runtime.py "$baseline" --engine apple
```

| Apple silicon / macOS 26.5.2 での中央値 | 変更前 | 変更後 | 削減率 |
| --- | ---: | ---: | ---: |
| AI の起動準備と後片付け（無視対象 1,000 ファイル、11 回） | 332.17 ms | 57.69 ms | 82.6% |
| `make check_health engine=docker`（25 回） | 201.72 ms | 85.23 ms | 57.7% |
| `make check_health engine=apple`（25 回） | 114.71 ms | 85.72 ms | 25.3% |

起動準備の測定は実際の launcher で全件のマスクを確認し、VM の実行時間を除きます。Docker Desktop 29.5.3 と Apple container 1.0.0 のヘルスチェックは実サーバーに接続します。イメージ取得、対話セッション、API の従量課金は別の指標です。

## 統合後の AI 起動時間

Apple silicon の同一端末で、基準 checkout `6091864` と公開イメージを組み合わせた従来の起動を、候補 arm64 イメージの `AI_TOOLS=cached` と比較しました。取得済みイメージを使い、Make の呼び出しから VM 終了までを測定しています。両方で一般ユーザー、同梱 skills、実際の Claude と Codex の起動を検証しました。テスト用ホームは条件ごとに独立させています。

| 条件 | PR #340（3 組） | SSH 共有の改修後（5 組） |
| --- | ---: | ---: |
| 従来の毎回更新（中央値） | 18.38 秒 | 23.47 秒 |
| キャッシュ作成を含む初回（1 回） | 6.83 秒 | 8.14 秒 |
| キャッシュ利用の繰り返し起動（中央値） | 1.55 秒 | 1.61 秒 |
| 繰り返し起動の待ち時間削減率 | 91.6% | 93.1% |

毎回更新する条件にはネットワークでの取得時間を含みます。Claude は両条件とも 2.1.332、Codex は従来の毎回更新が 0.172.0、キャッシュ利用時のイメージ同梱版が 0.169.0 でした。CLI の更新確認は明示的に選べます。運用方法は [CLI キャッシュの使い方](claude-codex/skills.md) を参照してください。

```sh
baseline=$(mktemp -d)
git archive 6091864 | tar -x -C "$baseline"
container image pull --platform linux/arm64 hinoshiba/claude-codex:202647
make build target=claude-codex engine=apple creater=localhost/acceptance tag=candidate nocache=n
python3 tests/benchmark-ai-tools.py --baseline-checkout "$baseline" \
    --baseline-namespace hinoshiba --baseline-tag 202647 \
    --creater localhost/acceptance --tag candidate --samples 5
```

SSH ファイル共有の選択を追加した checkout の `make check` は 189 件が成功しました。Mac 上でソースビルドした workbench と AI イメージを使い、`make check-apple` と 4 言語の [生成プロジェクトの実行](workbench/templates.md) も確認しました。`ssh_files=n` では、Apple の workbench・AI と内側の Docker workbench がそれぞれ選択した Agent の鍵で署名でき、別の Agent の鍵での署名は失敗しました。ゲストの root からもホストの SSH 設定と鍵の代用ファイルが見えないことを確認しています。実際の 1Password アプリの承認 UI は上記の対話確認に残ります。

## 空のユーザーキャッシュから最初の AI コマンドを使う

Apple silicon でイメージを展開済みにし、標本ごとに空のホームと新しい VM を用意しました。標準プラグインを有効にした測定では ECC も取得し、実際の CLI の起動とプラグインの配置を確認します。時刻は Mac の Make 呼び出しから数えています。

| 条件 | 変更前 | 変更後 |
| --- | ---: | ---: |
| 既定の毎回更新で両 CLI と標準プラグインの準備完了（中央値） | 44.93 秒 | 27.62 秒 |
| 既定の毎回更新で両 CLI の準備完了、プラグイン無効（各 2 回の中央値） | 24.59 秒 | 9.08 秒 |
| 同じバージョンで Codex と標準プラグインが最初に利用可能（各 3 回の中央値） | 26.67 秒 | 3.46 秒 |
| その同じセッションで Claude とそのプラグインも利用可能（各 3 回の中央値） | 26.71 秒 | 25.86 秒 |

最後の 2 行では、他のビルドや転送試験を実行していない時間帯に、従来の `cached` と統合版の `on-demand` を交互に実行しました。全 6 回とも Codex 0.169.0 と Claude 2.1.332 を使用しました。Codex が最初に使えるまでのゲスト受信量の中央値は 244.72 MiB から 1.64 MiB に減り、待ち時間は 87.0% 短縮しました。続けて Claude も使うと残りの取得が発生し、両方が使える時点での受信量は 244.72 MiB と 244.80 MiB でした。イメージの取得・展開は別途計測しています。[各条件の測定結果](https://github.com/hinoshiba/dockerfiles/pull/352)

```sh
python3 tests/benchmark-first-ai.py --tag native-acceptance --mode latest --samples 3
python3 tests/benchmark-first-ai.py --tag native-acceptance --mode on-demand --samples 3
```

## 継続して計測する CI の使用量

PR のイメージビルドでは、変更が 1 イメージに限られる場合のランナー割り当てが 8 件から 2 件になりました。全 8 イメージが対象の場合は依存関係の判定用に 1 件増えます。基準コミットまでの直近 30 件の first-parent 差分に同じ判定を適用すると、イメージビルドの割り当ては合計 240 件から 120 件になります。別ワークフローの launcher テストは macOS と Ubuntu の両方で実行します。[単一イメージ変更の実行](https://github.com/hinoshiba/dockerfiles/actions/runs/46439515720)・[全イメージ変更の実行](https://github.com/hinoshiba/dockerfiles/actions/runs/46440780428)

変更前後のコミットが手元にある場合、`python3 scripts/image_build.py --plan --base <変更前のSHA>` で対象イメージを確認できます。この公開リポジトリの標準 GitHub ホステッドランナーは無料です。割り当て数は実行資源の指標として記録します。[GitHub Actions の課金仕様](https://docs.github.com/en/billing/concepts/product-billing/github-actions#how-use-of-github-actions-is-measured)

## 空のホームからの workbench 起動

workbench は新しい作業ユーザーを作る際、イメージ内でグループ権限を設定してある Rust と Vim を使います。Rust のホーム直下だけ所有者を設定し、ツールチェーンとドキュメントを再帰的に変更する作業を省きます。Apple の実機試験は、一般ユーザーとしてのローカル Cargo パッケージのコンパイル・インストール、Rustup ツールチェーンの登録と解除、Vim の書き込みを含みます。

両イメージを同じエンジンに読み込んで次を実行します。各標本で新しいホストホームとコンテナを作り、Cargo と rustfmt の起動を確認して破棄します。初回イメージ取得は別途計測します。`--engine docker` で同じ手順を Docker Desktop に適用できます。

```sh
python3 tests/benchmark-workbench-cold.py --engine apple --samples 5 \
    --baseline localhost/before/workbench:baseline --candidate localhost/after/workbench:candidate
```

同じ Mac で他のビルドと転送試験が終了した後、変更前のイメージと統合版を各エンジンで 5 組ずつ交互に起動しました。空のホームから一般ユーザーの `cargo` と `rustfmt` を起動し、Vim の設定ディレクトリに書き込めることを確認するまでの中央値です。VM またはコンテナの終了を含みます。

| 実行環境 | 変更前 | 統合版 | 短縮率 |
| --- | ---: | ---: | ---: |
| Apple container | 1.99 秒 | 1.42 秒 | 28.6% |
| Docker Desktop | 6.60 秒 | 0.84 秒 | 87.3% |

他のビルドと並行した開発途中の計測では、Apple が 3.92 秒から 2.68 秒（各 5 回）、Docker が 20.39 秒から 2.63 秒（各 3 回）でした。[全標本と実行条件](https://github.com/hinoshiba/dockerfiles/pull/349)

## Claude と Codex の開発コマンド

`APPLE_AI_IMAGE` を指定した `make check-apple` は、Claude と Codex の各ランチャーで一般ユーザーの UID、選択した Agent での署名、および外部パッケージを取得しない Go と Rust のビルドを確認します。Go の実行結果を照合し、`cargo install --offline --path` で作ったコマンドをそのユーザーの PATH から実行します。

AI セッションでは `go`、`rustc`、`cargo`、`rustup` を直接呼べます。`cargo install` の保存先は作業ユーザーの `~/.cargo/bin` です。`~/.rustup` に既存の設定やツールチェーンがあればそれを優先し、空のディレクトリではイメージ同梱版を読み取り専用で使います。別の Rust を追加したいセッションでは `export RUSTUP_HOME="$HOME/.rustup"` で個人用の保存先を選べます。

workbench を新しい端末に導入し、その後 AI イメージを追加する場合の転送・展開は、独立した Apple ImageStore で確認できます。[Apple Silicon でのイメージ取得・展開](apple-cold-delivery.md)

## 統合版の実機結果

2026 年 12 月 1 日の Apple Silicon 端末で、`make check` の 208 件と、Apple container・Docker Desktop を対象とする `make check-apple` が成功しました。生成した Go、Rust、Node、Python の各プロジェクトで、通常の Docker 実行と SSH Agent による署名、Apple のオフラインテストを確認しました。通常の Docker 試験では、共有 Makefile の更新時刻がゲストの時計より 0.31〜0.32 秒先だったため GNU Make が警告を出しました。ビルド、出力、実行 UID、各テストの期待値はすべて一致しました。

Docker Desktop を動かしたまま、Mac の PATH から Docker CLI を外し、Docker ソケットを共有しない workbench でも `native-workbench-smoke.py` が成功しました。Apple の子 VM の生成、標準入出力、終了コード、読み取り専用マウント、セッション終了時の片付けを確認しました。

## iTerm2 で日本語ファイルを再描画する

既存の Screen/Vim グリッド試験は 36 条件の端末セルを調べます。実画面の描画は、署名済みの iTerm2 3.7.9 と ImageMagick 7 を用意した Mac で次のコマンドを実行して確認できます。検証用の Apple container サービスに対象の Workbench イメージを取得して、その参照を `WORKBENCH_IMAGE` に設定してください。

```sh
python3 tests/apple-iterm-redraw-smoke.py --image "$WORKBENCH_IMAGE" \
  --iterm-app /Applications/iTerm.app --output iterm-redraw.json
```

日本語ファイルと NERDTree を並べ、ファイル側にフォーカスした実際の Screen/Vim の端末出力を、ネットワークを切った使い捨てのゲストから採取します。91×28 と 40×24 のそれぞれで、強制再描画の前後を iTerm2 の Metal と従来レンダラーで比較します。成功時は 4 通りすべてで異なるピクセル数が 0 です。iTerm2 のバンドル ID、Developer ID Application 署名、配布元チームを検証してから、一時ホームとテスト専用の設定ドメインで起動します。JSON にはイメージの digest、iTerm2 のバージョン、端末出力の SHA-256 と比較結果が残ります。 [公開 Workbench の実行記録](benchmarks/public-workbench-iterm-cjk-redraw.json)・[iTerm2 の公開ビルド設定](https://github.com/gnachman/iTerm2/blob/c9b64756bb9968d2e6404961153e9f26634c8c70/iTerm2.xcodeproj/project.pbxproj)

## Screen の再起動と長時間の再接続

最終公開 Workbench の同一 OCI バイトを専用サービス内のローカルタグで起動した最初の 16 対では、旧来の監視方法で 64 起動中 63 件が成功しました。標準レイアウトの保持済みゲスト 1 件は、Vim 本体が応答していても準備確認が 90 秒以内に完了しませんでした。別途、同じ公開 digest への直接指定でも計測前に同種の失敗を 1 回記録しています。[64 起動の個別成績と失敗時の状態](benchmarks/retained-screen-diagnostics.json)

専用の Apple サービスに対象イメージを取得し、明示的なタグを含む参照を `WORKBENCH_IMAGE` に設定します。各ペアは標準と独自レイアウトをそれぞれ新規・保持済みで起動し、通常の Make コマンドで切断・再接続・終了を検証します。16 ペアで 64 起動です。

```sh
python3 tests/workbench-screen-smoke.py --image "$WORKBENCH_IMAGE" --pairs 16 \
  --keep-going --diagnostics-dir ./screen-failure --receipt screen-boots.json
python3 tests/workbench-screen-soak.py --image "$WORKBENCH_IMAGE" \
  --seconds 1800 --interval 300 --output screen-reconnects.json
```

タイムアウト時は選択した非公開ディレクトリに、該当ペア・起動番号、Make とゲストの有無、ウィンドウのタイトル、ゲストとホストのログ位置を保存します。取得した PTY 末尾は別ファイルに保存します。実際の Vim が生存する場合は、画面の状態を採取したあとにテスト用ファイルへの書き込みを確認します。90 秒以内の起動準備と初期のタイトル出力は従来どおり必須で、診断後もプロセスは失敗を返します。

長時間試験は同じ一般ユーザーのシェルを動かし続け、再接続するたびにプロセス ID とシェル変数を照合します。端末を 116×38、91×28、40×24 に変更し、ゲスト内でも `stty size` を確認します。最後にシェルの終了とテスト用ゲストの削除を確認します。

### GNU Screen 4.9.1 の起動中にウィンドウ一覧を照会する対照試験

`screen -Q windows` は選択中のウィンドウに一時メッセージを出します。メッセージ表示中に繰り返すと、Screen が Vim の PTY を読むタイミングまで変わります。起動試験では、新しい Vim のタイトルがログに届き、未操作のウィンドウに初期バッファが描画されたことを先に確認してから、セッション状態と 3 窓の名前を確認します。

専用の Apple サービスに Workbench を取得して、通常ユーザーのテスト HOME から次のコマンドを実行できます。制御試験は同じ Screen・Vim・初期サイズ・レイアウトを使い、Vim 起動の直前にゲートを設けて、5 秒間の連続照会と受動観察を交互に 3 対実行します。各試行の後半はキー入力もリサイズも行わず 7 秒間待ちます。

```sh
fixture=$(mktemp -d)
mkdir -m 700 "$fixture/home" "$fixture/work"
cp tests/screen-readiness-control.py "$fixture/work/control.py"
HOME="$fixture/home" make test engine=apple target=workbench apple_rootfs=n \
  tag=202648@sha256:b48c41e01aba012974d5ff76c0af50636044ac8568491819735124dee0d9e918 \
  auto_install=n ssh_agent=n ssh_files=n docker_socket=n \
  work_dir="$fixture/work" mount="$fixture/work" \
  cmd="python3 '$fixture/work/control.py' --output '$fixture/work/result.json'"
```

公開 arm64 Workbench 上の GNU Screen 4.9.1 / Vim 9.1 では、連続照会した 3 回はいずれも最初の Vim ログが 0 バイトで、最初の 5 秒に Vim の本文も描かれませんでした。照会を止めて 7 秒待つと、全回でタイトルと 22 行の初期画面が出ました。受動観察した 3 回では初回からタイトルと 22 行が確認できました。通常ランチャーにはこの定期照会がありません。外部ターミナルで別に発生した表示症状は、そのときの操作・端末出力を使って検証します。[交互に実行した 6 件とバージョン](benchmarks/public-screen-startup-query.json)・[検証対象の GNU Screen 4.9.1 ソース](https://ftp.gnu.org/gnu/screen/screen-4.9.1.tar.gz)

この制御試験の実 PTY を、署名を確認した iTerm2 3.7.9 の Metal と従来レンダラーの両方で描画しました。116×38 端末の左上 Vim ペイン内部 872×520 ピクセルで、連続照会中と照会停止 7 秒後では両レンダラーとも 453,440 ピクセルが変わりました。受動観察では両レンダラーとも変化は 0 でした。これは起動中の連続照会に対する出力で、日本語ファイルや NERDTree の再描画は上の独立したグリッド試験・実画面試験で検証します。[端末出力 SHA-256、比較範囲、ピクセル数](benchmarks/public-screen-query-iterm.json)

修正後の監視で 16 対 64 起動がすべて成功しました。標準レイアウトの 32 起動すべてで、操作前の Vim の新しいタイトルと初期バッファ、3 窓の名前と順序を確認しました。比較用のランチャーは `7f96549` と同一の実装です。1 対は公開タグと digest を直接渡し、15 対は同じ公開 index を指す専用サービス内のローカルタグを使いました。`make` の実装に #488 を含む `da2db4e` からも、公開タグと digest を直接指定した標準・独自の新規・保持済み 4 起動を別途確認しました。[64 起動と別枠 4 起動の成績、ランチャーと試験コードの SHA](benchmarks/public-screen-passive-boots.json)

## Docker と Apple の Workbench に同じテストを実行する

通常の Make ランチャーで非 root の Workbench を起動し、そこから実際の Docker デーモンに子を作ります。ホストと親が参照するデーモン ID、スペース入りのパス、子の書き込みの内容と所有者、読み取り専用マウント、Compose と内側の Make、ソケット無効化を確認したゲストで意図的にエラーを返し、Make が非ゼロで終了することを照合します。ホスト側と Docker デーモン側に使い捨て SSH エージェントを用意し、親と子が別々に署名したチャレンジをホストで検証します。

Docker デーモンと選択した親エンジンの両方に、テストする Workbench イメージを用意します。Linux または Docker Desktop では、ローカル Unix ソケットに接続できる一般ユーザーで実行します。2つのストアでタグが違う場合はそれぞれのタグを指定できます。

```sh
make check-workbench-docker DOCKER_WORKBENCH_IMAGE=hinoshiba/workbench:latest
make check-workbench-apple APPLE_WORKBENCH_IMAGE=hinoshiba/workbench:latest DOCKER_WORKBENCH_IMAGE=hinoshiba/workbench:latest
```

ランチャーを変更する PR は Linux/amd64 の公開 Workbench でこのテストを実行します。Workbench イメージをビルドする PR では、ビルド直後のイメージも対象です。

2026年12月5日、Apple M1 Pro（macOS 26.5.2、Apple container 1.7.1、Docker Desktop 4.101.0）で上記の両ターゲットを実行した。Apple 親はホスト側の鍵、子 Docker はデーモン側の鍵で署名した。Docker 親と子は両方とも指定したデーモン側の鍵で署名した。いずれも署名をホストで検証し、Compose と内側の Make から同じ共有先に書き戻せた。名前付き Workbench では、記号を含む作業ディレクトリ、パイプからのコマンド、localhost に限定した HTTP ポート、接続時だけの `root=y`、root で作ったセッションの再接続時の作業ディレクトリを照合した。

同じ Mac で標準と独自の Screen レイアウトを各2回起動し、両エンジンで計8回成功した。Apple 親から Docker ソケットを外した構成でも、Docker 互換コマンドで Alpine 3.22 の Apple 子コンテナを起動し、標準入出力、終了コード、読み取り専用の共有と終了時の片付けを確認した。これらの試験には一時 HOME を使用した。SSH の署名試験に使う鍵は実行ごとに生成する。[Docker の起動時間](benchmarks/docker-workbench-2026-12-05.md)・[Linux の rootless Docker の条件](container-runtimes.md#linux-の-rootless-docker)
