# Mac で継続して確認する利用要件

起動方法、共有ファイル、イメージ、CI を変更するときは、先に Issue に対象コマンド・現在の挙動・改善したいコストの単位を記録します。PR には、同じ入力での変更前後の数値、実行したテスト、利用者が確認する項目を記載します。ローカルイメージには検証用のタグを使い、切り戻しは対応する checkout と以前のイメージタグを組み合わせます。

## 回帰テスト

| 利用要件 | 実行するテストと合格条件 |
| --- | --- |
| Make の互換性 | `make check` の launcher テストで build・pull・test・start・attach・stop、名前・タグ、root、TTY、終了コード、ポートの loopback 公開を確認。workbench の `cmd` は Bash として、Claude/Codex の `ARGS` は引用符とドル記号を保った引数として届く |
| Apple workbench → Docker | `make check-apple` で一般ユーザーの UID と sudo、Docker サーバー疎通、`docker compose run`、`devcontainer up/exec`、内側の `make test engine=docker` を実行。スペースを含む共有パスに書いたファイルが Mac に戻る。Make 経由で作成したファイルはホストの利用者が所有する |
| SSH・1Password | 実機テストは使い捨ての鍵と Agent で、Apple の `SSH_AUTH_SOCK` と OpenSSH の `IdentityAgent` 用の別名から署名・検証する。Docker Desktop のブリッジは別経路。実際に利用者の鍵が選ばれることは下記の対話確認で検証する |
| ファイル共有 | Downloads と SSH 設定への書き込みは失敗し、known_hosts の追記と work の編集は Mac に残る。Git の初期設定を一般ユーザーで読み出せる。AI 初期化は既存のキャッシュファイルの所有者を維持する |
| AI のファイルマスク | 両エンジンの実機テストで、ファイル・ディレクトリ・別名経由のマスク、通常ファイルへの書き込み、終了後の一時ファイル削除を確認する |
| Docker 認証設定 | `make check` でダミーの復号コマンドを使用。初回の並行起動、復号失敗後の再試行、既存設定、外部の `DOCKER_CONFIG` と JSON のモード 0600 を確認する |
| 日常コマンドと言語環境 | 既存の `tests/workbench-image-smoke.sh` と `tests/composite-image-smoke.sh` で Git・Vim・screen・Docker・devcontainer、Python 拡張、Rust/Go/C++ のコンパイル、Node、locale を確認する。CI は該当イメージをビルドしてから実行する |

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
make check-apple APPLE_WORKBENCH_IMAGE=localhost/acceptance/workbench:candidate \
    DOCKER_WORKBENCH_IMAGE=localhost/acceptance/workbench:candidate
```

SSH Agent と Docker API の自動転送は独立しています。`ssh_agent=n docker_socket=n` を設定すると両方を省けます。既存の権限設定を変えて試すときは、新しい `cname` を使うと普段の workbench を維持できます。SSH 設定ディレクトリは従来どおり共有されるので、鍵ファイルの置き場所にも注意してください。Docker API を渡したコンテナは、その daemon が許可する別の bind mount を要求できます。`.ai-ignore` は対象のマウント上で働くため、Docker API の利用権限は別途判断します。[Docker の bind mount](https://docs.docker.com/engine/storage/bind-mounts/)

Docker バックエンドでは、作業ユーザーがグループ経由でソケットを利用する場合があります。Docker Desktop の SSH ブリッジで GID 0 が必要な場合、その補助グループはコンテナから読めるファイルにも適用されます。Docker CLI が接続する daemon と Agent ブリッジの組み合わせを確認してください。[Docker Desktop の SSH Agent 転送](https://docs.docker.com/desktop/features/networking/networking-how-tos/#ssh-agent-forwarding)

プロジェクトの `.claude-build` と `.codex-build` は、既定でコンテナ内の root が起動時に実行します。初めて開く checkout では、例えば `make target=claude CLAUDE_CMD=claude ai_build=n ssh_agent=n docker_socket=n` でプロジェクトの起動フックを省き、Claude の通常の権限確認を利用できます。作業フォルダと AI の永続設定はこの指定でも読み書きできます。

新規の共有キャッシュは 0700、`.claude.json` は 0600 で作ります。以前から使っている Mac では `stat -f '%Sp %N' ~/.shared_ai_cache ~/.shared_ai_cache/.claude.json` で現在のモードを確認できます。本人だけが使用する実ディレクトリ・ファイルであれば、`chmod 700 ~/.shared_ai_cache` と `chmod 600 ~/.shared_ai_cache/.claude.json` で同じ設定にできます。

### 1Password の対話確認

1Password でテスト対象の SSH 鍵の**公開鍵だけ**を `~/work/agent-check.pub` に保存します。選んだ鍵を実際に利用できるか、次のコマンドの終了コードと macOS の承認画面で確認できます。`ssh-add -T` は対応する秘密鍵を Agent に使わせて署名を検証します。[1Password の SSH クライアント設定](https://www.1password.dev/ssh/agent/compatibility)・[OpenSSH ssh-add](https://man.openbsd.org/ssh-add.1)

```sh
# Mac から Apple workbench を一度だけ起動する
make test target=workbench engine=apple cmd='ssh-add -T "$HOME/work/agent-check.pub"'

# 起動中の Apple workbench の中で、Docker 側の Agent も同じ公開鍵で確認する
make test target=workbench engine=docker cmd='ssh-add -T "$HOME/work/agent-check.pub"'
```

承認、拒否、ロック後の再認証、再 attach を確認します。Docker Desktop が別の Agent を選んでいる場合、2 番目だけが失敗し得ます。Issue には対象の経路と成功・失敗だけを記載します。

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

Apple silicon の同一端末で、基準 checkout `6091864` と公開イメージを組み合わせた従来の起動を、全変更を含む arm64 イメージの `AI_TOOLS=cached` と比較しました。取得済みイメージを使い、Make の呼び出しから VM 終了までを測定しています。両方で一般ユーザー、同梱 skills、実際の Claude と Codex の起動を検証しました。テスト用ホームは条件ごとに独立させています。

| 条件 | 実時間 |
| --- | ---: |
| 従来の毎回更新（3 回の中央値） | 18.38 秒 |
| キャッシュ作成を含む初回 | 6.83 秒 |
| キャッシュ利用の繰り返し起動（3 回の中央値） | 1.55 秒 |

繰り返し起動の待ち時間は **91.6% 減**でした。Claude は両条件とも 2.1.332、Codex は従来の毎回更新が 0.172.0、キャッシュ利用時のイメージ同梱版が 0.169.0 でした。CLI の更新確認は明示的に選べます。運用方法は [CLI キャッシュの使い方](claude-codex/skills.md) を参照してください。

```sh
baseline=$(mktemp -d)
git archive 6091864 | tar -x -C "$baseline"
container image pull --platform linux/arm64 hinoshiba/claude-codex:202647
make build target=claude-codex engine=apple creater=localhost/acceptance tag=candidate nocache=n
python3 tests/benchmark-ai-tools.py --baseline-checkout "$baseline" \
    --baseline-namespace hinoshiba --baseline-tag 202647 \
    --creater localhost/acceptance --tag candidate
```

統合 checkout の `make check` は 183 件が成功しました。Mac 上でソースビルドした workbench と AI イメージを使い、両エンジンの `make check-apple`、両複合イメージのツールチェーン検証、4 言語の [生成プロジェクトの実行](workbench/templates.md) も確認しました。実際の 1Password アプリの承認 UI は上記の対話確認に残ります。
