# workbench で言語プロジェクトを作る

作業ディレクトリで `template go`、`template node`、`template rust`、`template python` のいずれかを実行すると、単独で使える Makefile を生成します。既存の Makefile を置き換える場合は内容を退避してから確認に応答してください。既に生成したプロジェクトに更新を適用するには、更新済み workbench で別ディレクトリに生成し、独自の変更と合わせてください。

| 対象 | コンテナで実行するコマンド |
| --- | --- |
| 共通 | `make help`、`make d-attach`。標準入力が端末なら TTY を確保し、パイプも受け付けます |
| Go | `make d-modinit PKG_NAME=example.com/my/project`、`make d-mod`、`make d-test`、`make d-build`、`make d-clean`。ビルド対象は `cmd/*/` から選び、`BINS` と `OUTPUT_PATH` で変更できます |
| Python | `make d-test COOLDOWN_DAYS=14` で `tests/` の pytest を実行します |
| Rust / Node | `make d-attach` でシェルに入り、Cargo、rustc、Node、npm を実行できます |

既定のタグは workbench をビルドした checkout の `version/*/strict` から埋め込みます。Go のイメージ名は `golang` です。`make d-attach VERSION=タグ` や、互換イメージへの `TARGET=名前` 指定ができます。Docker CLI と、Bash・getent・useradd・setpriv を備えた Debian 系イメージを使います。Python は同梱 pip が古い場合だけ、日数指定に対応する pip 26.1.2 をユーザー用ホームに導入し、pytest と依存パッケージには指定した待機期間を適用します。[pip のアップロード日時による絞り込み](https://pip.pypa.io/en/stable/user_guide/#filtering-by-upload-time)

プロジェクトは `/src` に読み書き可能でマウントします。コンテナ内で UID/GID に対応するアカウントを準備してから、呼び出し元の UID/GID でコマンドを実行します。生成物の所有者を保ち、大きなプロジェクトでの再帰的な所有者変更を省きます。Git 設定と SSH ディレクトリは存在する場合に読み取り専用で渡します。Docker デーモンが参照できる絶対パスを使用してください。workbench からは通常 `~/git` または `~/work` を使用します。

SSH Agent には workbench から引き継いだ `DOCKERFILES_DOCKER_SSH_SOCK` を優先します。macOS から Docker Desktop を直接使う場合は Desktop のブリッジを利用します。転送すると、必要に応じてゲストユーザーの補助グループにソケットの GID を加えます。Desktop のブリッジでは GID 0 のファイルにもグループ権限でアクセスできます。`DOCKERFILES_SSH_AGENT_DISABLED=1 make d-attach` で Agent 転送を無効にできます。[Docker Desktop の SSH Agent 転送](https://docs.docker.com/desktop/features/networking/networking-how-tos/#ssh-agent-forwarding)

生成したプロジェクトで `make d-attach ssh_files=n` を使うと、SSH Agent を利用しながらホストの SSH ファイル共有を省けます。`ssh_files=n` で起動した workbench からは同じ設定を引き継ぎます。この動作を含むのは変更後のテンプレートで生成した Makefile です。

実機の回帰確認は、更新済みの workbench からこの checkout の `bash tests/project-template-smoke.sh` を実行します。共有 `~/work` の一時プロジェクトで4言語を動かし、使い捨て SSH Agent で署名を検証します。Go・Rust・Node・Python の arm64 イメージと、Python テスト用の PyPI アクセスを使用します。

`work <対象>` と `work-git <対象>` は `PATH_DOCKERFILES` に設定された checkout を呼び出します。`work-git` では `~/git` をマウントし、その配下で呼び出した場合は現在のディレクトリを引き継ぎます。テンプレートは Docker の bind 構文で扱えないカンマと二重引用符を含むマウント元を、実行前にエラーとして報告します。
