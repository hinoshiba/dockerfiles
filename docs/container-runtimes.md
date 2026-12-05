# コンテナ実行環境と workbench の互換性確認

`make target=workbench` は、対応する Apple silicon / macOS では Apple
`container` を優先し、それ以外では Docker を使用します。コンテナ内の OS は
これまでと同じ Linux / Ubuntu です。Dockerfile と配布する OCI イメージも共通です。

```sh
make target=workbench                       # ホストに応じて選択
make target=workbench engine=docker         # Docker を明示
make target=workbench engine=apple          # Apple container を明示
make target=workbench auto_install=n        # 実行環境の自動インストールを禁止
```

Apple container が未導入なら、Homebrew がある場合は `brew install container` を実行します。
Homebrew がない場合は、[Apple の最新 release](https://github.com/apple/container/releases/latest)
から署名済み installer package を取得します。配布 metadata に SHA-256 がある場合は照合し、
macOS の `pkgutil --check-signature` で署名の信頼性と、署名者が Apple の Containerization チームの Developer ID Installer であることを確認してから導入します。
この場合は macOS の管理者パスワードが必要になることがあります。`auto_install=n` では
どちらの方法による導入も行いません。

`engine=apple` は workbench 自体を Apple container で起動します。Mac で `make native-workbench` を選ぶと、許可済みイメージのオフライン `docker run` と、新しく生成した言語テンプレートの `make d-test-offline` を Docker daemon なしで実行できます。Docker Compose、devcontainers、書き込み・ネットワークを使う従来のテンプレートコマンド、その他の Docker API 操作には Docker daemon が必要です。Apple と Docker はイメージ、コンテナ一覧、ビルドキャッシュを個別に管理します。使用する環境にイメージを pull または build してください。[オフラインコマンドの実行条件](#workbench-内のオフラインコマンドを-apple-container-で実行する)

この変更の entrypoint を含むイメージを使用してください。公開イメージの更新前や
ソース変更の検証時は `make target=workbench localimg=y nocache=n` で手元からビルドできます。

## Linux の rootless Docker

標準の rootless context や `DOCKER_HOST` でローカルの rootless Docker Engine を選ぶと、Make は接続先の Unix ソケットをゲストの `/var/run/docker.sock` に渡します。自動判定には現在のユーザーが起動した `dockerd` との直接接続と Linux の UID マッピングを使います。ソケットプロキシ、リモート context、標準外のランタイムディレクトリ、または `/proc` の制限がある環境では、デーモンから見えるパスを `docker_socket=<path>` で指定できます。[Docker の rootless ソケット](https://docs.docker.com/engine/security/rootless/tips/)

Workbench 内の `docker run` は転送済みのソケットを使います。さらに Make で子 Workbench を起動すると、同じ rootless デーモンを選んでいる間は元のソケットを引き継ぎます。子への転送は `docker_socket=n` で外せます。`root=y` のシェルは通常 `HOME=/root` なので、内側の Make ではデーモンにも見えている共有ホームを使います。例えば共有したリポジトリから `HOME="$LOCAL_HOME" make test target=workbench root=y cmd=pwd` を実行できます。素の `docker run --mount` でソケットを渡す場合や、別のデーモンを選んで `docker_socket=<path>` を指定する場合は、そのデーモン側の bind 元パスを使います。

rootless Engine ではホストの自分の UID がコンテナ内の UID 0 に対応します。通常の非 root Workbench はホスト所有の `0700` ディレクトリや `0600` ファイルにアクセスできません。公開イメージ `202648` では、初回に作成する `~/.shared_cache` が `0700` のため、標準起動はシェルに入る前に `Permission denied` で終了します。

この場合は rootless Engine を選択した状態で `make target=workbench root=y` を使えます。シェルはゲストの名前空間内で root として動作し、子 Docker が共有先に作成したファイルもホスト上では自分の UID が所有します。Downloads の読み取り専用マウントは引き続き書き込みを拒否します。[Docker の UID/GID 対応](https://docs.docker.com/engine/security/rootless/uid-gid-mapping/)

## Apple で起動時に取得するプラットフォーム

`make start target=workbench engine=apple` と通常の `make target=workbench` は、新しいコンテナを作成する前に、実行用の Linux arm64 イメージを取得します。名前付きコンテナを再利用するときは再取得しません。`CONTAINER_DEFAULT_PLATFORM` を指定すると、起動前の取得と実行の両方に同じ指定が適用されます。amd64 専用イメージは Mac の Rosetta を利用できる環境で `CONTAINER_DEFAULT_PLATFORM=linux/amd64 make start target=<image> engine=apple` として起動してください。レジストリの取得に失敗した場合は、指定プラットフォームのキャッシュがある場合に限り続行します。[Apple 1.0.0 の pull・run の選択順](https://github.com/apple/container/blob/1.0.0/Sources/Services/ContainerAPIService/Client/DefaultPlatform.swift)・[実行時のイメージ取得](https://github.com/apple/container/blob/1.0.0/Sources/Services/ContainerAPIService/Client/Utility.swift)

公開 Workbench のタグに完全な index digest を付けると、通常の Linux arm64 起動はローカルの同一 index、arm64 マニフェスト、および設定を照合して再利用します。例は `make target=workbench engine=apple tag='<週タグ>@sha256:<64桁のindex digest>'` です。可変タグや未取得のプラットフォームはこれまで通り取得します。ストアの破損などで展開に失敗したときは、`CONTAINER_DEFAULT_PLATFORM=linux/arm64 make pull target=workbench engine=apple tag='<週タグ>@sha256:<64桁のindex digest>'` の成功を確認し、必要に応じて起動してください。

公式 Workbench の Linux arm64 起動で OCI の取得が必要になると、ランチャーはインストール済み CLI の `container image pull --help` を確認し、対応していれば 6 個の blob を同時取得します。短縮名では Apple の既定レジストリが Docker Hub と確認できた場合に適用します。古い CLI や確認できない設定ではネイティブの既定値を使います。取得数を個別に設定したい場合は、例えば `container image pull --platform linux/arm64 --max-concurrent-downloads 3 hinoshiba/workbench:<週タグ>@sha256:<index digest>` のタグと digest を実値に置き換え、同じ digest を Make に指定して起動できます。[ネイティブ取得と通常の Make 起動の測定結果](apple-cold-delivery.md#公開-workbench-の-oci-取得を-3-並列と-6-並列で比較する)・[Apple 1.0.0 の pull](https://github.com/apple/container/blob/1.0.0/Sources/ContainerCommands/Image/ImagePull.swift)・[Apple 1.7.1 の pull](https://github.com/apple/container/blob/1.7.1/Sources/ContainerCommands/Image/ImagePull.swift)

同じ公開 index を取得済みの M1 Pro で、新しい名前のゲストを毎回起動し、非 root の Cargo と rustfmt が終了するまでを交互に3組測定しました。通常の foreground Make の中央値は 3.169 秒から 1.440 秒へ短縮し、レジストリを照会する起動前の `container image pull` は各回1回から0回になりました。計測用 HOME では SSH と Docker の連携を無効にしました。[6回のコマンド・測定記録](benchmarks/apple-first-command/public-workbench-installed-pin.json)

全プラットフォームを保存するには、`CONTAINER_DEFAULT_PLATFORM` を設定せずに `make pull target=workbench engine=apple` を実行してください。Docker は従来の `docker pull` を呼び出します。

Apple M1 Pro、macOS 26.5.2、Apple container 1.0.0 で、公開 `hinoshiba/workbench:202648` を旧→新→新→旧の順で 2 組計測しました。各回ともサービス未登録、空の HOME・ストアから通常の `make start` で名前付きゲストを起動し、`make attach` で非 root の `cargo --version` と `rustfmt --version` を確認しました。各回の前後で同じ公開 index `sha256:b44cafb962403e9b455254d8d16e1ca4a28159090774f0c98c4d18501ad87dc6` を照合し、実行した arm64 マニフェストは `sha256:dde72b4c0119a9019aa8a6a4a0a4238b8a194a8cb9744379d731eac88945c069` でした。計測用ホームでは SSH・Docker ソケット・ホスト SSH ファイルを明示的に無効にしました。

| 実測項目 | 従来の通常起動 | 実行プラットフォームを指定した通常起動 |
| --- | ---: | ---: |
| 公開イメージの SHA-256 と一致した圧縮オブジェクト | 69 個、2,682,070,321 B | 32 個、866,880,163 B |
| Apple コンテンツストアの合計（vminit を含む） | 2,748,910,677 B | 933,720,519 B |
| 名前付きコンテナの起動時間、2 回の中央値 | 138.610 秒 | 65.011 秒 |
| 開始から初回コマンドの出力まで、2 回の中央値 | 139.064 秒 | 65.512 秒 |
| 初回コマンドまでの個別値 | 137.135 秒、140.993 秒 | 61.843 秒、69.182 秒 |

新方式でストアに入った 32 個は元の index と arm64 マニフェストに必要な 31 個でした。公開イメージ由来の保存量は 67.7% 減少し、今回の回線での初回コマンドまでの中央値は 52.9% 短縮しました。バイト数は実ストアで照合した値で、カーネル取得や HTTP/TLS の通信量は含みません。所要時間にはカーネルの導入とゲストの起動も含みます。

再計測にはサービス未登録の Mac で、新しい結果ファイルと、公開タグが現在指している index digest を指定します。旧版は同じスクリプトの `--checkout` を対象の checkout に、`--expect` を `all` に設定します。各回で一時ストアを作成・削除し、指定範囲外の公開オブジェクトを取得した場合は失敗します。

```sh
python3 tests/benchmark-apple-start.py --checkout "$PWD" \
  --image "hinoshiba/workbench:$tag" --index "$index_digest" \
  --expect arm64 --output result.json
```

## 共有ファイル・認証

| ホスト側 | コンテナでの用途 | アクセス |
| --- | --- | --- |
| `~/work`、`~/git` | 同じ絶対パスで作業 | 読み書き |
| `~/.shared_cache` | bash 履歴、Vim、screen の永続化 | 読み書き |
| `~/Downloads` | ダウンロードした資料の参照 | 読み取り専用 |
| `~/.ssh` | SSH 設定 | 読み取り専用 |
| `~/.ssh/known_hosts` | 接続先ホスト鍵の記録 | 単独の通常ファイルは読み書き、リンクは読み取り専用 |
| `~/.gnupg` 内の指定したファイル・ディレクトリ | GPG 鍵・信頼情報 | 読み取り専用 |
| `~/.gitconfig` | コンテナの Git 設定の初期値 | 読み取り専用 |
| `~/.docker.credential.gpg`、`~/.screen_layout` | Docker 認証・screen 設定 | 読み取り専用 |
| `~/.shared_ai_cache/.codex`、`.claude`、`.claude.json` | AI ツールの設定・認証・履歴 | 読み書き |
| `~/.shared_ai_cache` | workbench 内から起動する AI コンテナの状態・追加設定の検出。同じ絶対パスで共有 | 読み書き |
| `mount=<path>` | 任意の追加作業フォルダ | 読み書き |

Apple container の `--mount type=bind` は、1.0.0 ではファイルと Unix socket を
受け付けないため、共有には `--volume` を使用します。ホストの Unix socket は
仮想マシンとの通信として転送されます。
([Apple の mount parser](https://github.com/apple/container/blob/1.0.0/Sources/Services/ContainerAPIService/Client/Parser.swift),
[socket 転送実装](https://github.com/apple/container/blob/1.0.0/Sources/Services/RuntimeLinux/Server/RuntimeService.swift))

Apple container 1.0.0 は、ディレクトリとその直下の単一ファイルを別々にマウントすると、単一ファイルの共有元として親ディレクトリを予約します。workbench では `.ssh` 直下の項目を個別に共有し、通常ファイルの `known_hosts` だけを書き込み可能にします。AI コンテナでは `known_hosts` も読み取り専用です。新しい直下の項目名は次にコンテナを作成したときに反映します。シンボリックリンクはゲスト内に再現するので、共有していないホストのリンク先はゲストから参照できません。Apple workbench の AI 設定は `~/.shared_ai_cache` を一度マウントし、その中の設定にゲスト内からリンクします。[Apple の単一ファイルマウント仕様](https://github.com/apple/containerization/blob/0.33.3/docs/single-file-mounts.md)

表の読み書き権限はコンテナ内のマウント先で確認したものです。Apple の単一ファイル共有では、その親ディレクトリがゲスト VM のファイル共有に使われます。VM に渡す範囲そのものを限定する必要がある資料は、専用のホストディレクトリに置いて共有します。[Apple の共有範囲の説明](https://github.com/apple/containerization/blob/0.33.3/docs/single-file-mounts.md#trade-offs)

1Password の SSH Agent も通常の SSH Agent と同様に転送します。転送元は
`ssh_agent=<socket>` の明示指定、`ssh -G github.com` が返す使用可能な
`IdentityAgent`、`SSH_AUTH_SOCK` の順に選びます。これにより、macOS の標準 Agent と
1Password を併用している場合も GitHub 向けの設定を利用できます。別のホスト向けの
Agent を使う場合は `ssh_agent` を指定してください。設定先のソケットが見つからない場合や、Agent が終了して接続を受け付けなくなった場合は、ログイン Agent にフォールバックし、通常の `SSH_AUTH_SOCK` で利用できます。新規コンテナでは、欠落したプロバイダーのパスにログイン Agent を割り当てません。以前の起動で作られた名前付きコンテナには作成時のマウントが残るため、該当する場合は別の `cname` で起動してください。Apple で 1Password の起動を必須にする場合は、`ssh_agent` に実際の 1Password ソケットを明示すると、指定先に接続できないときに起動を中断します。確認には Unix ソケットの接続と切断だけを使います。
([1Password の Agent 設定](https://www.1password.dev/ssh/agent/compatibility))

Apple container では `--ssh` を使用し、コンテナ内の `SSH_AUTH_SOCK` は実行環境が設定します。
ホストの 1Password がロックされている場合や承認が必要な鍵は、通常どおりホストでの
解除・承認が必要です。鍵そのものをコンテナにコピーする必要はありません。
([Apple の SSH Agent 転送](https://github.com/apple/container/blob/1.0.0/docs/how-to.md#mount-your-host-ssh-authentication-socket-in-your-container))

検出した `IdentityAgent` のパスにも socket を転送するため、ホストの SSH 設定を
書き換える必要はありません。AI 用コンテナではホームパスを `/home/<user>` に、
workbench の `.ssh` 配下は共有先の `.host.ssh` に対応させます。ホストごとに異なる
複数の Agent を選択する設定は、利用する接続先それぞれで確認してください。

1Password を使い、Mac の SSH 設定や鍵ファイルをコンテナに渡したくない場合は `ssh_files=n` を指定します。ホスト側で `IdentityAgent` を読み取って転送元を選び、ゲスト側は `SSH_AUTH_SOCK` を使用します。この起動ではホストの `config`、`known_hosts`、鍵ファイルの自動共有と設定用ソケット別名を省きます。ホスト固有の接続先別名や既知ホストの記録を必要とする作業には既定の共有を使えます。

```sh
make target=workbench engine=apple ssh_agent="$HOME/Library/Group Containers/2BUA8C4S2C.com.1password/t/agent.sock"
make target=workbench docker_socket=/path/to/local/docker.sock
```

workbench 内から Docker コンテナを起動する場合、Docker daemon が参照できる
Agent socket が必要です。Apple の VM 内だけにある `SSH_AUTH_SOCK` は Docker
daemon から参照できないため、既定では従来の Docker Desktop 用
`/run/host-services/ssh-auth.sock` を使用します。別の Docker daemon を使用する場合は、
`docker_ssh_agent=/path/on/docker/host/agent.sock` でその daemon から見えるパスを指定します。
この情報は `DOCKERFILES_DOCKER_SSH_SOCK` として workbench とその子コンテナに引き継ぎます。

名前付きの Workbench、Claude、Codex に `make attach` する際に `docker_socket`、`docker_ssh_agent`、または `mount` を明示すると、作成時の割り当てと照合します。別の接続先やプロジェクトを使う場合は新しい `cname` で起動してください。 Docker Desktop が `/var/run/docker.sock` を VM 内の `/run/host-services/docker.proxy.sock` として報告する場合は、作成時に記録したパスの SHA-256、デーモン種別、指定した bind と実際の bind を照合します。以前のコンテナで元のパスが特定できない場合は、新しい `cname` で作成してください。

Docker の汎用ターゲット（言語イメージなど）も、名前付きコンテナの起動・再接続時に明示した `mount` と SSH Agent の daemon 側ソースを照合します。プロジェクトと Agent の組み合わせが異なる場合は、別の `cname` を使用してください。

Docker Desktop 経由の転送は Desktop 側の Agent 設定を使用します。Apple 側の
`ssh_agent` を指定しても、Desktop 側の Agent が自動で同じものへ切り替わるわけではありません。
1Password の鍵が必要な場合は、期待する公開鍵を読み取り専用で渡し、親と子のそれぞれで
`ssh-add -T /path/to/expected.pub` を実行すると、その鍵で署名できることを確認できます。

### Workbench で GnuPG の自動共有を選ぶ

既定ではホストの GnuPG 鍵と鍵束、失効証明書、暗号化済みの Docker レジストリ認証ファイルを読み取り専用で共有します。`make target=workbench gpg_files=n` でこれらの自動マウントを省けます。SSH agent と Docker ソケットは個別の起動設定に従います。`mount=` で指定したディレクトリにはその中身が見えます。このランチャーで作成した Workbench・Claude・Codex は、設定を指定した時だけ `/run` の下に作成ごとに異なる名前の空の読み取り専用 tmpfs を持ちます。子もこのランチャーを使えば、旧イメージの sudo が環境変数を消しても、通常のシェルと `sudo make` の両方で自動共有の停止を引き継ぎます。

ホストで鍵を追加した直後など、署名の検証時に GnuPG が読み取り専用の信頼データベースの更新を求めた場合は、Workbench の作成前にホストで `gpg --check-trustdb` を実行してください。

既存の名前付き Workbench にこの設定で接続するには、作成時にも `gpg_files=n` を指定します。以前の設定で作成した Workbench には新しい `cname` が必要です。Claude・Codex 自体には GPG ファイルの自動共有がありません。`make attach target=codex cname=… gpg_files=n`（Claude では `target=claude`）を実行すると、そのシェルから起動する子 Workbench に設定を引き継ぎます。専用 tmpfs がないゲストでは、起動済みのゲスト内で一般ユーザーへの切り替えと sudo を通して設定を保持できることを確認します。旧 sudoers が設定を消す場合や、停止中で確認できない場合は、`gpg_files=n` と新しい `cname` で作成してください。

### Workbench から Docker の子にディレクトリやソケットを渡す

`~/git` と `~/work` のプロジェクトは Mac と workbench に同じ絶対パスで共有されます。
それ以外のプロジェクトを使う場合は、Mac で実際のプロジェクトディレクトリに移動してから次のように起動します。
名前付き VM のマウントと Docker 側の Agent は作成時に決まるため、設定を変えるときは新しい `cname` を選んでください。
Docker 側の Agent だけを委譲する場合、子では通常の `SSH_AUTH_SOCK` を使用できます。子の SSH 設定に使用できない別名があっても、親から同じ `SSH_AGENT_ALIAS` と転送先のデーモンソケットを引き継いだ場合や `ssh_agent` で転送元を明示した場合に限って、その別名を追加します。
Docker エンジンの名前付き workbench でも、`start`・`attach` 時の明示的な `mount`、`docker_socket`、`docker_ssh_agent` を既存の bind と照合します。ソケットには作成時と同じデーモン側のパスを指定してください。

```sh
# Mac のプロジェクトディレクトリで実行。Docker Desktop 側の Agent を子に指定する例
project=$(pwd -P)
make -C "$HOME/git/github.com/hinoshiba/dockerfiles" target=workbench engine=apple \
    cname=workbench-project mount="$project" work_dir="$project" \
    docker_ssh_agent=/run/host-services/ssh-auth.sock
```

workbench の一般ユーザーのシェルはホームから始まります。共有したプロジェクトに `cd` してから、
次のように子のマウント元とアクセス権を指定できます。Docker は bind 元をデーモン側で解決します。
ゲスト専用の `/tmp` に生成したファイルを子に渡す場合は、先に共有ディレクトリへ配置してください。[Docker の bind mount](https://docs.docker.com/engine/storage/bind-mounts/#considerations-and-constraints)

```sh
# Workbench 内の共有プロジェクトで実行
docker run --rm --mount "type=bind,src=$(pwd -P),dst=/src,readonly" alpine:3.22 ls /src
```

ローカルの Docker に向けた `docker run` と `docker create` は、`-v` と `--mount type=bind` の
マウント元に書いた `/home/$USER/work`、`/home/$USER/git` とその配下を、対応する共有パスに変換します。
プロジェクト内のシンボリックリンクを経由する場合は、共有先で `pwd -P` を使って実パスを指定してください。
`docker_ssh_agent` を明示して起動すると、同じコマンドで元の `$SSH_AUTH_SOCK` または転送された
`IdentityAgent` の別名を bind 元に使えます。子の `SSH_AUTH_SOCK` には子のマウント先を設定します。
Docker の接続先を上書きする場合や `/usr/bin/docker` を直接使う場合は、そのデーモンから見えるパスを指定してください。

Compose の `./:/src` などの相対 bind は、共有したプロジェクトの Compose ファイルを基準に解決されます。
`/home/$USER/work` と `/home/$USER/git` 経由で入ったプロジェクトでは、workbench が
Compose の作業ディレクトリと `docker compose -f "$PWD/compose.yaml" …` のファイル指定に共有元のパスを使います。
ソケットの `source` にはデーモン側のパスを指定します。以下は Agent 転送を必要とするサービスに追加する設定です。一般ユーザーで実行するサービスには
そのソケットに接続できる UID または補助グループが必要です。[Docker Desktop の SSH Agent 転送](https://docs.docker.com/desktop/features/networking/networking-how-tos/#ssh-agent-forwarding)

```yaml
environment:
  SSH_AUTH_SOCK: /run/agent.sock
volumes:
  - type: bind
    source: "${DOCKERFILES_DOCKER_SSH_SOCK:?SSH agent forwarding is required}"
    target: /run/agent.sock
    read_only: true
    bind:
      create_host_path: false
```

保持した Apple VM を再起動するときは `make start target=workbench cname=<名前>` を使います。
新しく作成する保持 VM が Mac の環境変数 `SSH_AUTH_SOCK` だけを使う場合、再ログインでソケットのパスが変わっても、次の起動時に現在の Agent を転送します。再接続も `ssh_agent` を省略してください。実行中の転送元を確認できない VM への `ssh_agent=<path>` 指定は拒否します。
初回に `ssh_agent=<path>` または SSH 設定の `IdentityAgent` を使った VM では、再起動・明示的な再接続に初回と同じパスが必要です。以前のランチャーで作成し、環境変数のパスまで固定された VM もその設定を保持します。現在の Agent を自動選択するには、新しい `cname` で VM を作成してください。
初回に `ssh_agent=<path>` を明示し、通常の SSH 設定からそのパスを選べない場合は、再起動にも同じ引数を指定してください。[Apple の SSH 転送元選択](https://github.com/apple/container/blob/1.0.0/Sources/Services/RuntimeLinux/Server/RuntimeService.swift#L74-L87)

`.ai-ignore` 用の一時マスクは、共有する `~/.shared_cache` 内に作成し、AI コンテナの
終了時に削除します。これにより Apple workbench 内から Docker を起動する場合も、
Docker daemon が同じ絶対パスのマスクを参照できます。

`docker_socket=n` で Workbench・Claude・Codex を起動すると、ゲスト内の `make` や `sudo make` も Docker ソケットを子に渡さない設定を引き継ぎます。別の Docker context や `DOCKER_HOST` に接続した後も同じです。
子だけにソケットを渡すには `make target=workbench docker_socket=/var/run/docker.sock` のように、選択した daemon から見えるソケットを明示します。SSH Agent は独立して設定できます。
通常の起動でソケット共有が有効な場合、必要な daemon/socket が利用できなければランチャーは原因を表示して停止します。

## 通常の workbench で Docker コマンドの実行先を選ぶ

新しい Apple workbench では `docker_backend=auto` が既定です。例えば両方のエンジンに同じ `alpine:3.22` があれば、次のコマンドを Apple の子 VM で実行します。Mac で選んだ Docker ソケットは Compose、ビルド、通常のネットワーク、任意のシェルコマンドにも利用できます。

```sh
# Mac
make target=workbench

# workbench のシェル
docker run --rm --network none alpine:3.22 echo hello
WORKBENCH_DOCKER_BACKEND=docker docker run --rm --network none alpine:3.22 echo hello
```

Mac から `make target=workbench docker_backend=docker` または `make attach target=workbench docker_backend=docker` とすると、そのシェルは Docker に固定されます。Docker 固定で新規作成した VM には仲介用ソケットも渡しません。すでに開いているシェルでは `export WORKBENCH_DOCKER_BACKEND=docker` で切り替えられます。

自動振り分けは `--rm --network none` の短い操作を対象とし、`--read-only` と `--pull=never` も扱います。対象コマンドは `true`、`false`、`echo`、`pwd`、`uname -m`、`arch`、`cat /etc/os-release`、1〜5 秒の `sleep`、Go・Rust・Python・Node のバージョン表示です。対象イメージは `alpine:3.22` と、この checkout の `version/*/strict` が指定する公式言語イメージです。最初の対象コマンドで Apple 側の digest を固定し、毎回 Docker 側の Linux arm64 イメージと一致することを確認します。追加の環境変数・マウント・対話入力がある操作や、一致するイメージがない操作は Docker で実行します。明示した Docker の接続先、コンテキスト、プロキシ設定も優先します。

Apple のイメージがマルチアーキテクチャの index を指す場合は、ローカルストアの index のハッシュを検証し、全体に Linux arm64 マニフェストが 1 個だけあることを確認します。Docker 側で同じ index またはそのマニフェストの digest が確認できれば Apple に振り分けます。複数の arm64 がある場合や index を検証できない場合、コマンドはそのまま Docker で実行します。照合にダウンロードは不要です。

`make start` で起動した名前付き workbench には再 attach できます。仲介処理は VM の終了に合わせて終了します。以前に作った VM、`autorm=n` で保持する VM、`docker_socket=n` で隔離した通常の VM は元の設定を引き継ぎます。Docker ソケットなしで一般的なオフラインコマンドやプロジェクトテストを実行する手順は次節にあります。

両エンジンに同じ `alpine:3.22` を用意し、`python3 tests/workbench-routing-smoke.py --image <creator>/workbench:<tag>` を実行すると、Mac から両方の実行中コンテナを観測し、自動選択・各種の Docker 固定・後片付けを確認できます。

## workbench 内のオフラインコマンドを Apple container で実行する

Apple silicon の Mac で、Docker Desktop を起動せず、許可したイメージの単発コマンドを実行できます。Mac でイメージを準備し、名前付きの workbench をフォアグラウンドで開きます。

```sh
container image pull alpine:3.22
make native-workbench cname=offline native_images=alpine:3.22 native_project="$PWD"
```

workbench 内では、通常の `docker` コマンドで実行します。`/absolute/project` には Mac 側で指定したディレクトリの正規化済み絶対パスを入れます。

```sh
docker run --rm --network none --read-only alpine:3.22 uname -m
printf 'hello\n' | docker run -i --rm --network none --read-only alpine:3.22 wc -c
docker run --rm --network none --read-only -v '/absolute/project:/workspace:ro' -w /workspace alpine:3.22 ls
```

- `make target=workbench native_images=alpine:3.22` では従来どおり Docker ソケットも利用します。専用の `make native-workbench` はソケット共有を既定で省きます。この専用ターゲットでも `docker_socket=/absolute/path/to/docker.sock` で Docker の併用が可能です。
- 同じセッションに別の Mac 端末から `make attach target=workbench cname=offline` で参加できます。最初のシェルを終了するか、`make stop target=workbench cname=offline` を実行すると、VM、セッション用ソケット、固定 digest の一時参照を片付けます。既存の同名コンテナがある場合は別の名前を指定します。
- Apple で扱うのは `run --rm --network none --read-only IMAGE [引数...]` です。`-i`（パイプ・ファイル入力）、`-e KEY=value`、`-w /dir`、指定済みプロジェクトの `-v "<dir>:/workspace:ro"` に対応します。書き込み用の一時ルートが必要なら、Mac の起動時に `native_writable=y` を指定すると `--read-only` を省略できます。書き込み分は VM の終了まで Mac のディスクを使用します。
- 名前付き・バックグラウンドの子、TTY、任意のマウント、通常のネットワーク、Compose、ビルド、devcontainers、未登録イメージ、Docker コンテキストやグローバルオプションを使う処理は、その引数のまま Docker CLI に渡します。デーモンが必要な処理には Docker ソケットまたは明示した Docker の接続先が必要です。Apple が受理した処理は一度だけ実行し、終了コードと出力を呼び出し元に返します。
- Mac の仲介処理はこの workbench の専用 Unix ソケットで受け付けます。子 VM は Linux arm64、CPU 1 個、メモリは既定 256 MiB、同時 1 個、1 回 120 秒まで。標準入力、および標準出力と標準エラーの合計はそれぞれ 16 MiB までです。上限に達した処理はエラーを返します。子 VM を起動する Mac 側の `container run` には空のプロセス環境を渡します。子にはイメージ自身の環境設定と明示した `-e 名前=値` が入り、SSH Agent や Docker ソケットは自動共有されません。プロジェクトの読み取り許可は開いたディレクトリの inode に固定し、Mac 側でそのパスが置き換わっても元のディレクトリを指します。対応する inode パスを提供しないボリュームは起動時にエラーになります。

Apple container 1.0.0 の tmpfs はマウントオプションを指定できません。通常の `docker run --tmpfs` は Docker に委譲します。[Apple container の tmpfs 解析](https://github.com/apple/container/blob/1.0.0/Sources/Services/ContainerAPIService/Client/Parser.swift#L332-L339)

生成した言語プロジェクトの `make d-test-offline` は `--pull=never`、呼び出しユーザーの数値 UID/GID、許可済みディレクトリの読み取り専用 bind を使います。Go と Rust は一時ファイル上のテストバイナリを実行します。必要に応じて Mac のセッション開始時に `native_memory=512M` または `native_memory=1G` で子 VM の上限を選べます。[オフラインテスト](workbench/templates.md#読み取り専用でオフラインテストを実行する)

Mac 上の再現試験は `python3 tests/native-workbench-smoke.py --image <creator>/workbench:<tag>` で実行できます。作成した workbench に変更版のラッパーを含め、事前に Apple ストアに `alpine:3.22` を用意してください。Docker 側にも同じイメージを用意して `--docker-socket <path>` を追加すると、同一ゲストから各エンジンの実行時間を計測します。Apple container 1.0.0 のこの Mac では `true` を 5 回起動した中央値が Apple 1.040 秒、Docker Desktop 0.226 秒でした。このモードで削減できるのは、対象コマンドだけを実行するときに常駐させる Docker デーモンです。[Apple の実行アーキテクチャ](https://github.com/apple/container/blob/1.0.0/docs/technical-overview.md)

## ネットワークと端末の差異

`port=8000` は両方の実行環境でホストの `127.0.0.1:8000` に公開します。
コンテナ内のサービスは `0.0.0.0:8000` など、コンテナのネットワークインターフェイス
で待ち受けてください。コンテナ内の `127.0.0.1` はホストの localhost とは別です。

Apple container はコンテナごとに VM と IP アドレスを持ちます。Docker Desktop の
`host.docker.internal`、Docker のネットワーク名、Compose の名前解決をそのまま
Apple container に引き継ぐことはできません。ホストサービスへの接続にはホストの
到達可能な IP または Apple の DNS 設定を使用します。localhost 用 DNS の追加は
管理者権限が必要で、Private Relay にも影響するため、自動では変更しません。
([Apple のホストサービス接続手順](https://github.com/apple/container/blob/1.0.0/docs/how-to.md#access-a-host-service-from-a-container))

macOS 15 ではコンテナ間通信などの制限があるため、Apple container の自動選択対象は
macOS 26 以降です。Intel Mac と Linux は Docker を使用します。
([Apple の対応環境](https://github.com/apple/container#requirements),
[macOS 15 の制限](https://github.com/apple/container/blob/1.0.0/docs/technical-overview.md#macos-15-limitations))

対話起動と `attach` では TTY と標準入力を維持します。`make test` やリダイレクトされた
非対話実行では TTY のない環境も確認対象です。Docker の `detachKeys` 設定は Apple
container には適用されないので、普段の作業では `screen` の detach と、別端末からの
`make target=workbench` による追加シェルも確認してください。

iTerm2 で Screen の右ペインや上下分割の Vim を使い、文字入力後にカーソルが左端へ飛ぶ場合は、
更新した Mac 側の checkout から `make attach target=workbench engine=apple` で入り直してください。
名前付きの Workbench を使っている場合は、普段の `cname` も指定します。既定の Screen では
`Ctrl-t` に続けて `d` で作業を切り離せます。新しい接続で `screen -r` を実行すると元の編集を再開できます。
Apple container 1.0.0 の対話接続では、Mac の端末がゲストの LF に CR を追加し、Screen が
同じ桁のまま下へ移動する操作で物理カーソルが左端に戻る場合がありました。ランチャーは
対話接続中だけこの変換を抑え、終了時にホストの端末設定を復元します。
[Apple の対話接続処理](https://github.com/apple/container/blob/1.0.0/Sources/Services/ContainerAPIService/Client/ProcessIO.swift#L46-L54)・[端末フラグの設定](https://github.com/apple/containerization/blob/0.33.3/Sources/ContainerizationOS/Terminal.swift#L142-L148)・[M1 Pro と iTerm2 で照合したカーソル座標](benchmarks/public-workbench-split-cursor.json)

## 回帰確認の一覧

Docker 版については [移行前後の起動時間と再現手順](benchmarks/docker-workbench-2026-12-05.md) を参照してください。

コマンド別の合格条件、実機での `make check-apple`、1Password の対話確認、性能比較の再現手順は [Mac の受け入れテスト](apple-acceptance.md) にまとめています。

以下は移行時・実行環境更新時の確認項目です。自動テストの成功だけで、1Password の
実際の承認操作やネットワークの個別設定まで検証済みという意味にはなりません。
実機確認はテスト用のコンテナ名と一時フォルダを使い、日常利用のコンテナと分けます。

| 分野 | 確認する動作 |
| --- | --- |
| 実行環境選択 | macOS / Linux、Apple silicon / Intel、自動選択と明示選択、未導入時と自動インストール無効時 |
| 起動・終了 | pull、build、start、追加 attach、stop、対象イメージだけの clean、終了コード |
| 既存オプション | `tag`、`creater`、`cname`、`localimg`、`daemon`、`autorm`、`root`、`cmd`、`work_dir`、`mount`、`port` |
| OS・ユーザ | Ubuntu、UID/GID、ホームパス、sudo、ja_JP.UTF-8、Asia/Tokyo、root 起動 |
| 端末 | TTY、端末サイズ変更、Ctrl-C、screen、別窓の追加 attach、標準入力・出力のパイプ |
| 共有フォルダ | ホスト→コンテナと逆方向の更新、作成したファイルの UID、空白入りパス、読み取り専用マウント |
| 設定・永続化 | Git 設定、known_hosts 更新、GPG 読み出し、bash 履歴、Vim 状態、screen ログ |
| SSH・1Password | Agent の socket、一般ユーザでの接続、鍵一覧取得、署名要求、ロック解除・承認、再 attach |
| ネットワーク | DNS、外部 HTTPS、ホストから公開ポートへの接続、ホストへの接続、コンテナ間通信 |
| Docker 連携 | workbench 内の `docker version`、`docker run`、`docker compose version`、テンプレート、devcontainers |
| Claude / Codex | 共有キャッシュ、ホストの既定設定を変更しないこと、`.ai-ignore`、起動前ビルド、追加引数、skills |
| ビルド | 両 runtime で同じ Dockerfile、バージョンタグと latest、proxy build args、キャッシュ指定 |
| コマンド・ツールチェーン | 既存の日常コマンド、Python 拡張モジュール、Node/npm、Go、Rust/clippy/rustfmt/rust-analyzer、Docker CLI/Compose |

```sh
# 実行環境を使わない launcher / runtime の回帰テスト
python3 -m unittest discover -s tests -p 'test_*.py'

# 実機での一回限りの起動例（runtime ごとに実行）
make test target=workbench engine=apple cmd='id'
make test target=workbench engine=docker cmd='id'

# 独立した対話確認用コンテナ
make target=workbench engine=apple cname=workbench-check
make stop target=workbench engine=apple cname=workbench-check
```

イメージ軽量化では、ビルド途中の Python ソース・成果物、パッケージキャッシュ、
重複する Node 配布物を除去する方針です。コマンドや toolchain の削減とは分けて扱い、
サイズ比較は同じアーキテクチャ・バージョン・圧縮条件で行います。

## Issue #308 の実機検証記録（2026-11-21）

Apple silicon / macOS 26.5.2 / Apple container 1.0.0 と、独立した検証用
Docker Engine 29.10.0（Linux arm64）で確認しました。

- `make check`: 102 件の回帰テストとシェル構文確認。
- 同じ workbench イメージで `tests/workbench-image-smoke.sh` が両 runtime とも成功。
  日常コマンド、Python 拡張、Rust / Go / Node、Docker CLI / Compose、locale を確認。
- Apple 側の実起動で UID/GID、sudo、空白を含むホーム・共有パス、Downloads の
  読み取り専用、known_hosts 更新、Git 設定、GPG の読み取り専用キーによる署名を確認。
- テスト専用 SSH Agent と鍵で、`IdentityAgent` の socket 別名経由のアクセスと
  Agent による署名・検証を確認。Apple が生成する socket のモード・親ディレクトリも修正。
- DNS・外部 HTTPS、localhost 公開ポート、Apple コンテナ間、VM gateway 上の
  ホストサービスへの接続を確認。TTY 初期サイズ・実行中のリサイズ・Ctrl-C、
  screen のセッション作成・一覧・終了も確認。非対話端末からのデーモン起動、
  初期化直後の追加 attach、停止・自動削除、root 起動も確認。
- Apple workbench 内から `docker version`、`docker compose version`、
  `docker run` とそのコンテナの外部通信を確認。Docker 側でも Make 経由のユーザ作成・sudo を確認。
- 同日の公開 arm64 workbench と比較して、PATH 内の実行可能コマンド名 754 個、
  インストール済みパッケージ名 289 個の削除はゼロ。圧縮イメージは約 1.025 GB から
  約 762 MB へ、約 25.6% 削減。Python の既存の不足だった bz2 / lzma / sqlite3 も修復。

1Password アプリ本体のロック解除・承認 UI、個人の実鍵による認証、利用者固有の VPN / DNS、
AI サービスへの実ログインはこの検証に含めません。自動インストールは既存環境を変更せず
モックで分岐・署名検証・失敗時の中止を確認しました。Docker Desktop 固有のネットワーク・
Agent 動作が必要な場合は `engine=docker` を使用できます。

## Issue #336 の AI イメージ容量と互換性（2026-11-30）

Apple silicon、macOS 26.5.2、Apple container 1.0.0 で `claude-codex` を Linux arm64 向けにビルドしました。比較対象は 2026-11-28 公開の arm64 マニフェスト `hinoshiba/claude-codex@sha256:bcb990cd580608fdfb7c654100f83532e078d71e1f2d00924c161138727e9cb4` です。両方とも Python 3.12.16、Node 26.13.1、Go 1.27.4、Rust 1.100.0 を使用しています。

| Linux arm64 の OCI レイヤー | 公開イメージ | 改修後 | 削減率 |
| --- | ---: | ---: | ---: |
| 圧縮済みレイヤーの合計 | 1,402,768,132 bytes | 960,690,338 bytes | 31.5% |
| 展開したレイヤー tar の合計 | 4,454,181,888 bytes | 3,544,189,440 bytes | 20.4% |

Python のソースとアーカイブ、`n` が展開した Node の二重コピー、pip と npm の取得キャッシュをビルド中に削除しました。測定値は初回配布のレイヤー容量です。既存レイヤーを共有する環境での転送量はローカルにある内容で変わります。[Docker のビルド推奨事項](https://docs.docker.com/build/building/best-practices/)

PATH 内の実行可能コマンド名 703 個とインストール済み Debian パッケージ名 233 個は、公開イメージと全件一致しました。以前は読み込めなかった Python の `bz2`、`lzma`、`sqlite3` は、圧縮・展開とインメモリ SQL の実行で検証しています。オフラインのコンパイル試験は C++、CGo、Rust で成功し、同梱 Codex 0.169.0、Dev Container CLI 0.90.0 と Docker Compose の起動も確認しました。

候補のビルドと機能試験は次のコマンドで再実行できます。

```sh
make build target=claude-codex engine=apple localimg=y nocache=n
image=localhost/claude-codex:latest
container run --rm --network none --interactive --entrypoint /bin/bash \
    --env "EXPECTED_PYTHON=$(cat version/python/strict)" \
    --env "EXPECTED_NODE=$(cat version/node/strict)" \
    --env "EXPECTED_GO=$(cat version/golang/strict)" \
    --env "EXPECTED_RUST=$(cat version/rust/strict)" \
    "$image" -s < tests/composite-image-smoke.sh
```

レイヤー容量は `container image save --platform linux/arm64` で保存した OCI アーカイブから集計します。`container image inspect` の arm64 variant の digest に対応するマニフェストを読み、各 `layers[].size` を合算します。展開容量は各 gzip レイヤーを解凍した tar ストリームのバイト数の合計です。

## workbench と AI イメージの初期化

workbench・Claude・Codex は、イメージに同梱した `/usr/local/lib/dockerfiles/guest-init.sh` で作業ユーザー、SSH のファイル別マウント、転送ソケットを準備します。workbench は初回セットアップと再接続をロックで調停し、AI イメージはその後に選択した CLI と skills を準備します。Docker の bind mount は既存グループへの参加でアクセスを許し、Apple 側でゲストに作ったソケットにはゲストの所有権を設定します。

通常のビルドは `make build target=workbench` または `make build target=claude-codex` です。低レベルのビルドコマンドを使う場合は、`python3 scripts/image_build.py workbench` などで、その checkout のコンテキスト、Dockerfile、target、バージョン引数を確認できます。共通の初期化コードを変更すると、CI とローカルの両方で 2 イメージが再ビルド対象になります。

## 複合イメージのコールドビルドを比較する

`claude` と `codex` は同じ `claude-codex` イメージを使います。`workbench` と `claude-codex` は、Ubuntu、Rust、Go、Node、Python の各ビルド段階を共有します。Python は Ubuntu 上で PGO を有効にしてコンパイルします。静的ライブラリと標準ライブラリのテストも残し、組み込み用の C プログラムを実行して検証します。Node はリリース署名から検証したアーカイブを展開し、Go は公開チェックサムと照合します。[Node.js の署名検証](https://github.com/nodejs/release-keys) ・ [Go の配布物と SHA-256](https://go.dev/dl/)

CPython のソースを展開する前に、`dockerfiles/shared/cpython-source.sha256` のファイル名と SHA-256 を照合します。週次の Python 更新 PR は、PSF の配布 API から該当する gzip ソースのチェックサムを取得し、`version/python/strict` と一緒に更新します。手動で版を変更するときは、公式リリースの「Gzipped source tarball」の値を `SHA256  Python-<版>.tgz` の形式で記録し、`python3 scripts/version_lifecycle.py --check-files` で版との対応を確認してください。リリース署名の検証手順は PSF が公開しています。[Python のソース配布](https://www.python.org/downloads/source/) ・ [PSF の署名検証手順](https://www.python.org/downloads/metadata/sigstore/)

以下はリポジトリのルートから実行します。2 イメージを別々に `--no-cache` でビルドし、ビルダーの既存キャッシュを削除せずに各工程を実行します。Apple の基本イメージ、OS のファイルキャッシュ、ネットワーク経路は Mac の現状を使用します。同じビルダーの共有キャッシュを試す際は、1 個目を `--no-cache` でビルドした直後に、2 個目の `--no-cache` を外します。[Apple container のビルドコマンド](https://github.com/apple/container/blob/1.0.0/docs/command-reference.md#container-build) ・ [BuildKit の並列ビルド](https://docs.docker.com/build/buildkit/)

```bash
args=(
    --build-arg "strict=$(cat version/ubuntu/strict)"
    --build-arg "PYTHON_VERSION=$(cat version/python/strict)"
    --build-arg "PYTHON_MAJOR=$(cat version/python/major)"
    --build-arg "NODE_VERSION=$(cat version/node/strict)"
    --build-arg "GO_VERSION=$(cat version/golang/strict)"
    --build-arg "RUST_VERSION=$(cat version/rust/strict)"
)
for target in workbench claude-codex; do
    (cd dockerfiles && /usr/bin/time -p container build --no-cache --arch arm64 --memory 4g \
        --progress plain --target "$target" --file shared/Dockerfile \
        "${args[@]}" --tag "localhost/comparison/$target:test" .)
done
python3 tests/measure-composite-layers.py \
    localhost/comparison/workbench:test localhost/comparison/claude-codex:test
```

容量の測定では、Linux arm64 の OCI マニフェストから圧縮済みレイヤーのサイズを読みます。`unique_pair_bytes` は両方のイメージを取得する際に必要な異なるレイヤーの合計、`ai_after_workbench_bytes` は workbench を取得した後に AI イメージのために追加で必要なレイヤーの合計です。マニフェストや通信ヘッダーのサイズは含みません。

### Issue #345 の実測結果（2026-11-30〜12-01）

M1 Pro の Mac（macOS 26.5.2、Apple container 1.0.0、ビルダー 2 CPU / 4 GiB）で同じバージョンの Ubuntu、Rust、Go、Node、Python を使用しました。旧 Dockerfile は `c2be756`、共有 Dockerfile の初稿は Rust の一覧順と Python のレイヤー分割を変更する前の実装です。時間はコマンド開始からローカルのイメージ読み込み完了までの各1回の実測値です。「独立」は両方とも `--no-cache`、「連続」は workbench を `--no-cache` でビルドした直後に同じビルダーで AI をビルドした場合です。

| ビルド構成 | workbench 秒 | AI 秒 | 両方で共有する B | workbench 取得後の追加 B | 2 イメージ合計 B |
| --- | ---: | ---: | ---: | ---: | ---: |
| 旧 Dockerfile、独立 | 734.37 | 689.34 | 28,965,318 | 931,757,066 | 1,800,231,407 |
| 共有 Dockerfile 初稿、独立 | 416.62 | 438.28 | 162,328,940 | 798,272,095 | 1,665,090,318 |
| 共有 Dockerfile 初稿、連続 | 416.62 | 59.25 | 786,255,993 | 174,339,164 | 1,041,157,387 |
| 最終版、独立 | 400.41 | 381.92 | 562,322,841 | 398,269,991 | 1,265,086,801 |
| 最終版、連続 | 400.41 | 47.01 | 786,254,537 | 174,338,355 | 1,041,155,165 |

最終版の独立ビルドでは、workbench 取得後の AI 追加レイヤーが旧版比で 57.3% 減り、空のストアに 2 イメージを取得する合計が 29.7% 減りました。2 回のビルド時間の合計は 1,423.71 秒から 782.33 秒へ 45.0% 短縮しました。共有キャッシュを使う連続ビルドの追加レイヤーは旧版比 81.3% 減、2 イメージの合計は 42.2% 減でした。単体の圧縮サイズは独立ビルドで workbench が 866,816,810 B、AI が 960,592,832 B です。レジストリの料金は計測対象外です。

独立ビルドでは Rust のコンポーネント一覧をソートすることで、301,106,019 B のレイヤーが同じ SHA-256 になりました。Python では PGO を有効にしてコンパイルした実行ファイル、ライブラリ、拡張を標準ライブラリと追加パッケージから分け、98,887,882 B のレイヤーが同じ SHA-256 になりました。最終版と旧版で PATH 上の実行可能コマンド名（workbench 804、AI 703）、インストール済み Debian パッケージ名（297、233）、CPython の動的拡張名（各 75）の集合が一致しました。
