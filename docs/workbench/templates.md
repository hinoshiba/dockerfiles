# workbench で言語プロジェクトを作る

作業ディレクトリで `template go`、`template node`、`template rust`、`template python` のいずれかを実行すると、単独で使える Makefile を生成します。既存の Makefile を置き換える場合は内容を退避してから確認に応答してください。既に生成したプロジェクトに更新を適用するには、更新済み workbench で別ディレクトリに生成し、独自の変更と合わせてください。

| 対象 | コンテナで実行するコマンド |
| --- | --- |
| 共通 | `make help`、`make d-attach`。標準入力が端末なら TTY を確保し、パイプも受け付けます |
| Go | `make d-modinit PKG_NAME=example.com/my/project`、`make d-mod`、`make d-test`、`make d-build`、`make d-clean`。ビルド対象は `cmd/*/` から選び、`BINS` と `OUTPUT_PATH` で変更できます |
| Python | `make d-test COOLDOWN_DAYS=14` で `tests/` の pytest を実行します |
| Rust / Node | `make d-attach` でシェルに入り、Cargo、rustc、Node、npm を実行できます |

既定のタグは workbench をビルドした checkout の `version/*/strict` から埋め込みます。Go のイメージ名は `golang` です。`make d-attach VERSION=タグ` や、互換イメージへの `TARGET=名前` 指定ができます。Docker CLI と、Bash・getent・useradd・setpriv を備えた Debian 系イメージを使います。Python は同梱 pip が古い場合だけ、SHA-256 を確認した pip 26.1.2 をユーザー用ホームに導入します。pytest と依存パッケージの導入後に、初期化に使った pip も待機期間を満たす最新版へ入れ替えます。[pip のアップロード日時による絞り込み](https://pip.pypa.io/en/stable/user_guide/#filtering-by-upload-time)

プロジェクトは `/src` に読み書き可能でマウントします。コンテナ内で UID/GID に対応するアカウントを準備してから、呼び出し元の UID/GID でコマンドを実行します。生成物の所有者を保ち、大きなプロジェクトでの再帰的な所有者変更を省きます。Git 設定と SSH ディレクトリは存在する場合に読み取り専用で渡します。Docker デーモンが参照できる絶対パスを使用してください。workbench からは通常 `~/git` または `~/work` を使用します。

SSH Agent には workbench から引き継いだ `DOCKERFILES_DOCKER_SSH_SOCK` を優先します。macOS から Docker Desktop を直接使う場合は Desktop のブリッジを利用します。生成したコンテナはゲストユーザーの UID/GID でソケットの書き込み権限を確認し、ソケットの所有グループへの参加が必要な場合だけ、その GID を加えます。それでも書き込めない場合は、プロジェクトのコマンドを起動する前にエラーを返します。Desktop のブリッジでは GID 0 のファイルにもグループ権限でアクセスできます。`DOCKERFILES_SSH_AGENT_DISABLED=1 make d-attach` で Agent 転送を無効にできます。[Docker Desktop の SSH Agent 転送](https://docs.docker.com/desktop/features/networking/networking-how-tos/#ssh-agent-forwarding)

Git と SSH は、共有した SSH 設定の接続先ごとの `IdentityAgent` と Git の `core.sshCommand` を使用します。`IdentityAgent none` の接続先では OpenSSH が Agent 認証を無効にし、Agent を指定していない接続先では `SSH_AUTH_SOCK` を使用します。1Password の `~/.1password/agent.sock` と macOS の `~/Library/Group Containers/2BUA8C4S2C.com.1password/t/agent.sock` は、選択したソケットと Docker 側のソケットが同一と確認できる場合に、選択した方のパスで使えます。別の Docker context や接続先を指定した場合は、デーモン側で選んだソケットを通常の `SSH_AUTH_SOCK` から使用します。Apple workbench から Docker の子にこの対応を引き継ぐには、起動時に `docker_ssh_agent=<Docker デーモン側のパス>` を明示してください。既存の名前付き workbench を更新する場合は、新しいコンテナ名で作成すると転送元の対応が記録されます。Docker Desktop が提供する Agent と、Mac で 1Password が提供する Agent は個別に選択できます。[OpenSSH の IdentityAgent](https://man.openbsd.org/ssh_config.5#IdentityAgent)・[1Password の SSH クライアント設定](https://www.1password.dev/ssh/agent/compatibility)

生成したプロジェクトで `make d-attach ssh_files=n` を使うと、SSH Agent を利用しながらホストの SSH ファイル共有を省けます。`ssh_files=n` で起動した workbench からは同じ設定を引き継ぎます。この動作を含むのは変更後のテンプレートで生成した Makefile です。

実機の回帰確認は、更新済みの workbench からこの checkout の `bash tests/project-template-smoke.sh` を実行します。共有 `~/work` の一時プロジェクトで4言語を動かし、使い捨て SSH Agent で署名を検証します。Go・Rust・Node・Python の arm64 イメージと、Python テスト用の PyPI アクセスを使用します。

`work <対象>` と `work-git <対象>` は `PATH_DOCKERFILES` に設定された checkout を呼び出します。`work-git` では `~/git` をマウントし、その配下で呼び出した場合は現在のディレクトリを引き継ぎます。テンプレートは Docker の bind 構文で扱えないカンマと二重引用符を含むマウント元を、実行前にエラーとして報告します。

## 読み取り専用でオフラインテストを実行する

更新後に生成した4言語の Makefile では、`make d-test-offline` でローカルに用意したイメージを使います。プロジェクト全体を子コンテナの `/workspace` に読み取り専用で渡し、呼び出した UID/GID で実行します。ルートも読み取り専用で、作業ファイルと空のコンパイラキャッシュには毎回新しい `/tmp` を使用します。ネットワークを切り、SSH ファイル・Agent・Docker ソケットを渡さず、イメージが手元になければ失敗します。`TARGET` と `VERSION` で使用するイメージを選べます。

| 言語 | コマンドと必要な入力 |
| --- | --- |
| Go | `go test -mod=vendor -p=1 -count=1 -timeout 30s ./...`。イメージ内のツールチェーンを使い、外部モジュールは事前に `vendor/` に揃えます。[Go の vendoring](https://go.dev/ref/mod#vendoring) |
| Rust | `cargo test --offline --locked --target-dir /tmp/target`。対応する `Cargo.lock` が必要です。外部 crate を使う場合は、ソースを同梱し Cargo の source replacement を設定します。[Cargo test](https://doc.rust-lang.org/cargo/commands/cargo-test.html) |
| Node | `node --test` で標準テストランナーが探索するテストを実行します。使う依存パッケージは Linux arm64 用にプロジェクトまたはイメージに用意します。[Node.js test runner](https://nodejs.org/api/test.html) |
| Python | `python -B -m unittest discover -s tests` で標準の unittest を実行します。pytest の専用機能や Django のテスト環境が必要な場合は、既存の `make d-test`、または依存を用意した開発環境の管理コマンドを使います。[unittest の探索](https://docs.python.org/3/library/unittest.html#test-discovery) |

例えば Mac の `~/work` または `~/git` 配下の Go プロジェクトから、対応するバージョンの公式イメージを一度取得し、次のように workbench を開きます。

```sh
repo="$HOME/git/github.com/hinoshiba/dockerfiles"
project=$(pwd -P)
container image pull --platform linux/arm64 golang:1.27.4-alpine
make -C "$repo" native-workbench cname=project-tests work_dir="$project" \
    native_project="$project" native_images=golang:1.27.4-alpine native_memory=1G \
    docker_socket=n ssh_files=n ssh_agent=n
```

workbench 内の同じディレクトリで、生成済み Makefile に対し `make d-test-offline VERSION=1.27.4-alpine` を実行します。Go の標準ライブラリを含むコンパイルでは、空のキャッシュから 256 MiB の子 VM でメモリ不足を確認しました。小さな Go モジュールは 1 GiB で、Node・Python・Rust の小さなプロジェクトは既定の 256 MiB で確認しています。大きなテストには子 VM ごとの制限（CPU 1 個、120 秒、出力 16 MiB）も適用されます。

生成したターゲットは Docker ラベル `io.github.hinoshiba.native-tmpfs=private-test` で、実行可能な Apple の専用 tmpfs の利用を明示します。このマウントは Apple 上では `nosuid`・`nodev` を指定できません。Mac の仲介処理は、読み取り専用の許可済みプロジェクト、非 root の呼び出しユーザー、全 capability の削除、`/bin/setpriv --no-new-privs` を含む指定が一致した場合にだけ起動します。イメージにはこの `setpriv` が必要です。Docker 上では既定の `nosuid,nodev` を保ち、Go/Rust のみテスト実行のため `exec` を加えます。

通常の Docker では対象タグを `docker pull` で用意し、生成済みプロジェクトで同じ Make ターゲットを使います。デーモンが同じ絶対パスを参照できる必要があります。Bind 元が見つからなければテストは失敗します。`d-attach` や Go/Python の `d-test` は、従来どおり書き込み可能な開発用の経路を使います。

Mac での再現には次のテストを使用できます。合格と意図した失敗を別々の新規コンテナで実行し、UID/GID、書き込み範囲、ネットワーク経路、ソケット、ホストのファイルを検証します。

```sh
python3 tests/offline-project-smoke.py go --workbench localhost/workbench:candidate --tool-image golang:1.27.4-alpine
python3 tests/offline-project-smoke.py python --engine docker --tool-image python:3.12-slim
```
