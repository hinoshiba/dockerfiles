dockerfiles
===

作業用コンテナをサクッと管理できるmakefileとその構成群  

Apple silicon / macOS 26 以降では Apple container を優先します。
`engine=docker` で Docker を明示でき、Linux と Intel Mac は従来どおり Docker を使います。
未導入の Apple container は Homebrew、または Apple 公式の署名済み package で導入します（`auto_install=n` で無効化）。
ホストに Python 3 が必要です。[実行環境と互換性確認](./container-runtimes.md) も参照してください。

Apple workbench、子コンテナ、SSH Agent、共有ファイルの検証手順は [Mac の受け入れテスト](./apple-acceptance.md) を参照してください。
Docker 版の初回起動と再利用時の所要時間、標準エンジンでの再測定手順は [Linux Workbench の計測結果](./docker-workbench-linux.md) にあります。

Apple workbench 内の `docker` は、両エンジンで同じ arm64 イメージを確認できた短いオフラインコマンドを Apple container に振り分けます。Compose や通常のネットワークを使うコマンドは Docker を使います。Mac から `make target=workbench docker_backend=docker` で起動すると、そのセッションの `docker` を Docker に固定できます。開いているシェルでは `WORKBENCH_DOCKER_BACKEND=docker docker run …` で 1 回だけ切り替えられます。[対象コマンドと実行条件](container-runtimes.md#通常の-workbench-で-docker-コマンドの実行先を選ぶ)

Apple silicon Mac で公式イメージを初めて取得するとき、`make target=workbench` と、最新版 CLI を使う `make target=claude`・`make target=codex` は利用可能な準備済みディスクを自動で選びます。通常の OCI レイヤーから起動するには `make target=codex apple_rootfs=n` のように指定します。通常のイメージを取得済みの場合はそのイメージを使います。[両 CLI とプラグインの初回起動時間](apple-cold-first-command.md#公開-ai-の両-cli-とプラグインの実行時間)・[起動オプション](options.md)・[配布と検証](apple-rootfs-publication.md)

Apple container の `registry.domain` を変更している場合、通常の `make target=codex` や `make target=workbench` はそのレジストリを使います。Docker Hub の公式イメージを選ぶには `make target=codex creater=docker.io/hinoshiba` と指定します。短縮名でレジストリを確認できないとき、準備済みディスクを必須にする `apple_rootfs=y` にはレジストリ名も指定してください。

Apple での AI パッケージの先行取得は、プロジェクトやホームの `.npmrc`、マシンの `$PREFIX/etc/npmrc`、`npm_config_globalconfig` などの npm 設定やプロキシを検出すると、ゲストの通常の npm インストールに任せます。プラグインの Git 設定は個別に確認します。

## 基本的な使い方

1. `<repository>/dockerfiles/<image name>/Dockerfile` を作成する
	* 含めるファイルがある場合は、`<repository>/dockerfiles/<image name>/files` 配下に入れておく
2. `make target=<image name>`
	* build時に、環境変数の、`http_proxy`, `https_proxy` を活用できるので必要に応じて設定しておく
		* それらの変数は、起動後のコンテナには引き継がれない
	* build時には、週単位でtagがつき、latestが更新される
		* 強制的に古い環境を利用する場合は、`start attach` で個別起動し、`TAG`オプションでバージョンを指定
	* オプションについては、[オプション詳細](./options.md) を確認
3. 作業を行う
	* 別窓が必要になった場合、`make target=<image name>` で追加attachができる
4. `make stop target=<image name>`
	* イメージの停止を行う
		* 各種コンテナは、デフォルトで、daemonモード、rmオプション有効で起動するので、データ削除に注意
5. `make clean target=<image name>`
	* イメージの削除を行う

### 特別な使い方: イメージ名: workbench

* 概要
	* 作業用コンテナを起動できます
	* カレントユーザを自動的にコンテナへ作成します
		* ENTRYPOINT で作成するので、イメージ上は反映されません
		* カレントユーザの環境変数ファイルをいくつかマウントもします
			* [ユーザ作成スクリプト ローカルマウントセクション一覧](../dockerfiles/workbench/exec_user.sh)
	* docker outside docker がいじれるようにしてあります。mountのpathは、host側のpathになるので気をつけてください
* [利用準備](./workbench/setup.md) をした環境で利用できる
* 編集
	* `make target=workbench localimg=y daemon=n` のように、オプションを指定することで、localモードで動作しつつ、debugが容易
* 便利なセットアップ
	* `alias work='cd ~/git/github.com/hinoshiba/dockerfiles && make target=workbench'` を、host側の.bashrcに登録することで、workコマンドで一発起動

### 特別な使い方: イメージ名: claude-codex (`make target=claude` / `make target=codex`)

* 概要
	* Claude Code / OpenAI Codex を、カレントの作業ディレクトリにマウントして起動します
	* host の `~/.shared_ai_cache/` 配下 (`.claude`, `.codex`, `.claude.json` 等) をマウントし、認証・設定・履歴を永続化します
		* host のデフォルトの `~/.claude*` / `~/.codex*` には一切触れません (集約先を分離)
		* `make install` で `~/.shared_ai_cache/` とサブディレクトリを作成します
	* 起動時に「標準skills (plugins)」を自動セットアップします
		* Claude Code → Codex 連携 (`openai/codex-plugin-cc`)
		* Codex → Claude Code 連携 (`sendbird/cc-plugin-codex`)
		* 公式のコードセキュリティ plugin (`security-guidance@claude-plugins-official`)
* 詳細・無効化方法は [標準skills (plugins)](./claude-codex/skills.md) を参照
* coding のノウハウを書き溜める [coding-knowhow skills](./claude-codex/coding-skills.md) の置き場所も用意しています


## コンテナなしで使う skills

このリポジトリを Claude Code / Codex で開くと、共通の coding skills を自動発見します。
[配置と追加方法](./claude-codex/coding-skills.md)、
[ECC plugin](./claude-codex/everything-claude-code.md)、
[Fable 5 資料の検討](./claude-codex/fable5-review.md) を参照してください。

## バージョン更新とビルド

`make build target=workbench` などのビルドは、checkout 内の `version/` から
Ubuntu と各言語のバージョンを渡します。PR でも同じ値でビルド・実行検証します。
Go / Rust / Node / Python のバージョン変更は workbench と claude-codex の再ビルドにも反映されます。
Dockerfile を直接使う場合は `scripts/image_build.py <image>` が出力する `build_args` を
各 `--build-arg` に渡してください。

週次配布と master への push では、配布対象に workbench と claude-codex の両方が含まれると、amd64 と arm64 の各ネイティブランナーで両ターゲットをまとめてビルドします。共通ステージはアーキテクチャごとに 1 回実行し、両イメージで同じレイヤーを使います。片方だけに関係する変更は、そのイメージだけを配布します。週次と push が重なったときは同じ配布先のジョブをキューで順に実行し、順番が来た時点のデフォルトブランチからビルドします。実際に配布したコミットはジョブのサマリーに記録します。[Docker Buildx Bake](https://docs.docker.com/build/bake/targets/)・[GitHub Actions のキュー](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency)

BuildKit と QEMU を更新するときは、次のコマンドで公式タグの OCI index の `Digest` と、`linux/amd64`、`linux/arm64` の両方のマニフェストを確認します。対応するリリースタグでも同じ index を指すことを確認し、共通アクションの digest とリリース名を PR で更新します。PR 検証と公開はこの設定を共有します。[共通アクション](../.github/actions/setup-image-builder/action.yml)・[Docker の設定](https://docs.docker.com/build/ci/github-actions/configure-builder/)

```sh
docker buildx imagetools inspect docker.io/moby/buildkit:buildx-stable-1
docker buildx imagetools inspect docker.io/tonistiigi/binfmt:latest
```

PR の検証用ワークフローを変更すると全 8 イメージで検証します。テストだけの変更で master にイメージを再配布することはありません。Workbench の設定ファイルと検証用ワークフローを同時に変更した場合は、全 8 イメージを検証し、Workbench だけを配布します。

リポジトリのルートから PR の検証対象（`images`）、master への push で実行する配布ジョブ（`publish_groups`）、各イメージのタグとバージョン引数を確認できます。

```sh
python3 scripts/plan_image_changes.py --base origin/master
python3 scripts/release_images.py --images '["workbench","claude-codex"]' | docker buildx bake -f - --print
```
