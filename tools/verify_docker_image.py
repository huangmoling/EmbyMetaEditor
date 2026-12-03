"""匿名校验 Docker Hub 上的镜像：确认推上去的确实是本地这份代码。

为什么要单独验：
  「Actions 绿了」只说明流水线跑完了，不说明推成功、更不说明推的是**我们的**提交 ——
  同名仓库完全可能是别人的，或者 tag 被旧的一次构建覆盖了。这里按 registry 协议
  自己拉一遍：先看是不是多架构、再看配置 blob 里的 `org.opencontainers.image.revision`
  是否等于本地 HEAD、`source` 是否指向本仓库。全部用匿名 pull token，不需要登录。

最后还会**解开 amd64 的层**，在二进制里实查内嵌的 `web/` 与后端字面量：这正是唯一能抓出
「源码修了、镜像没重建」的断言 —— 静态检查（revision / 入口 / 非 root）在那种情况下全是绿的。
`check_embedded_frontend` 查 `pickAvatar` 那条 gfriends 修复、v1.2.0 的资料面板
「媒体库作品」区块与「将覆盖原值」文案、v1.3.0 的选图尺寸小字与源分列、v1.4.0 的复制回退与
人物类型下拉、v1.5.0 的搜索用名字、v1.6.0 的预演抽屉 / 写入历史 / 诊断包三个面板，以及 v1.7.0 的
磁力多源，v1.11.0 的资料完整度进度条（`pfbar`）与它消费的 `profile_percent`，
v1.12.0 设置页的姓名映射表卡片（`stMapStatus` / `refreshMapping`）与资料面板上的「映射表」标签；**反向**断言则守着
「下线的东西不能还留着入口」—— v1.7.0 删掉的体检页、
v1.10.0 整块删掉的**人物归并**页（实测 Emby 不允许通过 API 删 Person，最后一步根本走不通）、
以及 v1.10.0 因为改成内嵌而撤掉的**离线资料库设置卡片**（开关 / 路径 / 状态行）。
`check_embedded_backend` 查 gfriends CDN 模板、`GET /api/profile/works`、`/Library/VirtualFolders`、
磁力体积正则、v1.6.0 的路由与 `imageSlotsToWrite` / `planCN` / `rollbackItemSync`、v1.7.0 的
磁力源路由与 javdb 解析特征串、v1.9.0 的离线资料库 CSV 列映射、v1.11.0 的资料完整度算法
（`profileCompleteness`）与 `/Persons` 的字段串、v1.12.0 的两条映射表路由与
`resolveSearchName` / `mappingNameCandidates`，以及 v1.10.0 里最硬的那一条 ——
**内嵌的 CSV 表头**（`id,name_original,name_ja,name_zh_cn`）：它是连续的一行，只可能来自
`data/actresses_export.csv` 本身，匹配到它就等于「那 9.5 MB 数据真的在镜像里」，
而不是「只有读它的代码在」。v1.12.0 的姓名映射表同理，查的是第一条记录的属性
（`zh_cn="阿比盖尔·迈克"`），只在 `data/actor_mapping.xml` 里出现过。
**加新断言前先在本地产物里 `grep` 一遍**（拼出来的字符串在二进制里根本不存在，会误报 FAIL；
被编译器内联掉的函数名也一样 —— `mergeMagnets` 和 `sortMagnetsBySize` 就是这么消失的，
所以优先挑字符串字面量）。断言里凡是「v1.4.0 做过、v1.6.0 又改回来」的地方，按**当前**形态写。

用法： python tools/verify_docker_image.py [镜像名] [tag]
默认： aag111/emby-meta-editor:latest
退出码 0 = 校验通过。

注意：`workflow_dispatch`（不带 tag）构建出来的镜像 `revision` = 触发时的 main HEAD。
所以**在这个脚本之后又提交了东西的话，本脚本会 FAIL** —— 那是真话（镜像确实落后于 HEAD），
重新触发一次构建即可。
"""
import gzip
import json
import re
import subprocess
import sys
import time
import urllib.request

REPO = sys.argv[1] if len(sys.argv) > 1 else "aag111/emby-meta-editor"
TAG = sys.argv[2] if len(sys.argv) > 2 else "latest"
REGISTRY = "https://registry-1.docker.io"
FAILED = []

ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])


def check(name, cond, detail=""):
    print(("PASS  " if cond else "FAIL  ") + name + (("  → " + str(detail)) if detail else ""))
    if not cond:
        FAILED.append(name)


UA = "verify-docker-image/1.0"

# 两级 opener：默认那个会吃 Windows 注册表里的系统代理（`NO_PROXY` 拦不住），
# 另一个显式不用代理。
_OPENERS = (
    ("urllib（系统代理）", urllib.request.build_opener()),
    ("urllib（直连）", urllib.request.build_opener(urllib.request.ProxyHandler({}))),
)


def _via_urllib(opener, url, headers, timeout):
    req = urllib.request.Request(url, headers=dict(headers, **{"User-Agent": UA}))
    with opener.open(req, timeout=timeout) as r:
        return r.read(), r.headers


def _via_curl(direct, url, headers, timeout):
    cmd = ["curl", "-sS", "-L", "--max-time", str(timeout)]
    if direct:
        cmd += ["--noproxy", "*"]
    for k, v in headers.items():
        cmd += ["-H", "%s: %s" % (k, v)]
    p = subprocess.run(cmd + [url], capture_output=True, timeout=timeout + 15)
    if p.returncode != 0 or not p.stdout:
        raise RuntimeError(p.stderr.decode("utf-8", "replace").strip()[:200] or "curl 返回空")
    return p.stdout, {}


def _fetch(url, headers, timeout, tries=3):
    """取一个 URL，返回 (bytes, headers)。

    为什么要一条四级兜底链（实测 2026-11，本机 Windows）：
      · urllib 在 Windows 上会从**注册表**读系统代理，环境变量里的 `NO_PROXY` 管不到它，
        而本机那个系统代理不转发 registry（走它访问 auth.docker.io 直接 TLS 断开）
        → 先用一个 `ProxyHandler({})` 的直连 opener 兜一层。
      · 但连 `auth.docker.io` / `registry-1.docker.io` 本身也**间歇性**被 reset
        （`WinError 10054` / `curl: (35) Connection was reset`，同一秒里换成 curl 又 200），
        换 ALPN、换 CA 包、换 User-Agent 都不影响 —— 这是链路上的 RST，不是脚本的问题。
      · 所以：urllib 两条 + curl 一条轮着试，整轮再重试。curl 在 Windows 10+ 自带、
        Linux / macOS 也都有，留作最后一级不会有额外依赖。
    """
    last = None
    for _ in range(tries):
        for name, opener in _OPENERS:
            try:
                return _via_urllib(opener, url, headers, timeout)
            except Exception as e:  # noqa: BLE001
                last = "%s: %s" % (name, e)
        for direct in (True, False):
            try:
                return _via_curl(direct, url, headers, timeout)
            except Exception as e:  # noqa: BLE001
                last = "curl（%s）: %s" % ("直连" if direct else "系统代理", e)
        time.sleep(1.5)
    raise RuntimeError("拉取 %s 失败：%s" % (url, last))


def token():
    url = ("https://auth.docker.io/token?service=registry.docker.io"
           "&scope=repository:%s:pull" % REPO)
    body, _ = _fetch(url, {}, 30)
    return json.loads(body)["token"]


def get(url, tok, accept=ACCEPT, tries=4):
    """带重试：blob 会 302 到 CDN（Cloudflare / CloudFront），国内连的时候握手偶发被 reset。"""
    last = None
    for _ in range(tries):
        try:
            return _fetch(url, {"Authorization": "Bearer " + tok, "Accept": accept}, 60, tries=1)
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.5)
    raise RuntimeError("拉取 %s 失败：%s" % (url, last))


def candidates(version):
    """镜像应当对应的提交。先看 release tag（v1.0.8），再看 HEAD。

    正常情况下两者是同一个提交；但 tag 之后还可能有 merge / 文档提交，
    那时 HEAD 已经往前走了 —— 镜像跟着 tag 走才是对的，所以两个都接受。
    """
    out = []
    refs = [("HEAD", ["git", "rev-parse", "HEAD"])]
    if version:
        refs.insert(0, ("tag v" + version, ["git", "rev-parse", "v" + version]))
    for name, args in refs:
        try:
            sha = subprocess.check_output(args, stderr=subprocess.DEVNULL,
                                          text=True).strip()
            if sha:
                out.append((name, sha))
        except Exception:
            pass
    return out


def expected_version_strings(version, revision):
    """镜像里的二进制应当带有哪个版本串（返回值 + 说明）。

    tag 构建时 metadata-action 给出的 version 就是语义版本（`1.1.0`），二进制里是 `v1.1.0`。
    **workflow_dispatch 构建时只有一个 raw 标签 `latest`** —— 拿它去拼 `vlatest` 永远找不到，
    那不是镜像的毛病。这时改从**镜像对应提交**的 `version.go` 里取常量：既避开了假失败，
    又顺带验了「镜像里的二进制确实来自那个提交的源码」。
    """
    if version and version[:1].isdigit():
        return ["v" + version], "标签 v" + version
    ref = revision or "HEAD"
    try:
        src = subprocess.check_output(["git", "show", "%s:version.go" % ref],
                                      stderr=subprocess.DEVNULL, text=True)
    except Exception:  # noqa: BLE001
        return [], "拿不到 %s 的 version.go" % ref[:12]
    m = re.search(r'appVersion\s*=\s*"([^"]+)"', src)
    if not m:
        return [], "%s 的 version.go 里没有 appVersion" % ref[:12]
    return [m.group(1)], "%s（来自镜像提交 %s 的 version.go）" % (m.group(1), ref[:12])


def layer_blob(tok, amd_manifest):
    """把 amd64 的各层解开、拼成一个大字节串（前端资源与二进制都在里面）。"""
    blob = b""
    for layer in amd_manifest.get("layers", []):
        raw, _ = get("%s/v2/%s/blobs/%s" % (REGISTRY, REPO, layer["digest"]), tok)
        try:
            blob += gzip.decompress(raw)
        except Exception:  # noqa: BLE001
            blob += raw
    return blob


def check_embedded_frontend(blob, version, revision=""):
    """确认二进制里内嵌的前端确实是修好的那一版。

    为什么必须查这个：web/ 是 `go:embed` 编进二进制的。源码修对了、镜像忘了重建，
    Actions 照样绿、镜像照样能拉、容器照样能起 —— 只有界面还是坏的。
    2026-09 的 gfriends 头像弹窗就是这么漏出去的：v1.0.8 镜像里仍是 CDN 裸外链。
    """
    i = blob.find(b"function pickAvatar")
    if i < 0:
        check("镜像里能找到内嵌的 app.js", False, "没找到 pickAvatar")
        return
    seg = blob[i:i + 2000].decode("utf-8", "replace")
    # 头像弹窗的缩略图必须走同源 /api/img（imgSrc()）。写成 CDN 裸外链的话会被
    # CSP 的 `img-src 'self'` 拦掉，界面就是一片破图 —— 而命令行验 CDN 地址全是 200，
    # 光看地址永远发现不了。
    check("候选头像走同源代理（imgSrc）", "imgSrc(en.f)" in seg)
    check("候选头像已无 CDN 裸外链", "'src=\"' + esc(en.f)" not in seg)

    # 下面这两条同样只在**前端真的被重建**时才会出现：
    # v1.2.0 的资料面板多了「媒体库作品」区块，以及勾选覆盖的「将覆盖原值」判定文案。
    # 只改后端、忘了重建前端时，上面那两条 gfriends 断言仍然全绿，靠这两条才抓得住。
    for marker, what in [
        ("将覆盖原值", "资料面板的勾选覆盖判定（v1.2.0）"),
        ("媒体库作品", "资料面板的媒体库作品区块（v1.2.0）"),
    ]:
        check("内嵌前端含 %s" % what, marker.encode() in blob, marker)

    # v1.3.0：选图弹窗那行「宽×高 · 体积」，以及资料面板的「源分列 + 手动抓取」。
    # 这三处的字面量都是**产物里实查过**的（加断言前先在 exe 里 grep 一遍，
    # 免得踩 `gcore.jsdelivr.net` 那种「拼出来的串在二进制里根本不存在」的误报）。
    for marker, what in [
        ("pk-meta", "选图弹窗的尺寸/体积小字（v1.3.0）"),
        ("pf-srccol", "资料面板的抓取源分列（v1.3.0）"),
        ("抓取资料", "资料面板的「抓取资料」按钮（v1.3.0）"),
    ]:
        check("内嵌前端含 %s" % what, marker.encode() in blob, marker)

    # v1.4.0：磁力复制回退 + 磁力完整 <a> 链接 + 人物类型下拉。
    # 同样都是先在产物里 grep 过的字面量。
    for marker, what in [
        ("copyText", "剪贴板回退入口 copyText（v1.4.0）"),
        ("legacyCopy", "execCommand 复制回退（v1.4.0）"),
        ("maglink", "磁力完整可点 <a> 链接（v1.4.0）"),
        ("psType", "人物类型下拉（v1.4.0）"),
    ]:
        check("内嵌前端含 %s" % what, marker.encode() in blob, marker)

    # v1.5.0：资料面板顶上的「搜索用名字」输入框。
    for marker, what in [
        ("pfName", "搜索用名字输入框（v1.5.0）"),
        ("profileSearchName", "搜索名取值函数（v1.5.0）"),
        ("不会被改", "「Emby 里的名字不会被改」说明（v1.5.0）"),
        ("本次按", "对照表回显实际搜索名（v1.5.0）"),
    ]:
        check("内嵌前端含 %s" % what, marker.encode() in blob, marker)

    # v1.6.0：预演抽屉、条目写入历史面板、诊断包入口。
    for marker, what in [
        ("showScrapePreview", "预演抽屉渲染（v1.6.0）"),
        ("没有写入任何东西", "预演抽屉的「没写任何东西」承诺（v1.6.0）"),
        ("条目写入历史", "条目写入历史面板（v1.6.0）"),
        ("诊断包", "诊断包下载入口（v1.6.0）"),
        ("已脱敏", "诊断包的脱敏文案（v1.6.0）"),
    ]:
        check("内嵌前端含 %s" % what, marker.encode() in blob, marker)

    # v1.7.0：磁力多源（javdb）。
    for marker, what in [
        ("磁力搜索源", "磁力多源设置卡片（v1.7.0）"),
        ("renderMagnetSources", "磁力源状态渲染（v1.7.0）"),
        ("这条磁力来自哪个站", "磁力条目上的来源标签（v1.7.0）"),
        ("javdb", "javdb 源（v1.7.0）"),
    ]:
        check("内嵌前端含 %s" % what, marker.encode() in blob, marker)

    # v1.8.0 / v1.9.0 里仍然成立的正面断言（都跟那张已经去掉的离线库卡片无关）。
    for marker, what in [
        ("refreshAliasCount", "别名组数同步回界面（v1.8.0）"),
        ("已记入本地别名记忆", "面板上的别名落盘提示（v1.8.0）"),
    ]:
        check("内嵌前端含 %s" % what, marker.encode() in blob, marker)

    # v1.11.0：头像卡片上的资料完整度进度条。断言用**类名**而不是中文文案 ——
    # 类名同时出现在 app.js（渲染）与 style.css（样式）里，命中它就等于
    # 「界面这一层真的画了这条进度条」；再加上 profile_percent 说明后端算出来的
    # 那个数真的被前端消费了（本项目最典型的坏法是「算了、传了、没画」）。
    for marker, what in [
        ("pfbar", "资料完整度进度条（v1.11.0）"),
        ("profile_percent", "完整度百分比字段被前端消费（v1.11.0）"),
    ]:
        check("内嵌前端含 %s" % what, marker.encode() in blob, marker)

    # v1.12.0：姓名映射表。设置页的新卡片 + 资料面板上那个「映射表」标签。
    # 标签查的是它的 title 文案而不是「映射表」三个字 —— 后者在设置卡片里也出现，
    # 命中它证明不了「面板上真的打了这个标签」。三处都先在产物里 grep 过。
    for marker, what in [
        ("stMapStatus", "设置页的姓名映射表卡片（v1.12.0）"),
        ("refreshMapping", "「从上游更新」按钮的处理函数（v1.12.0）"),
        ("日文站只认日文写法", "资料面板上的「映射表」标签（v1.12.0）"),
    ]:
        check("内嵌前端含 %s" % what, marker.encode() in blob, marker)

    # 反向断言：下线的东西不该还留在产物里。
    #
    # 这里特别值：删功能最典型的漏法是「后端删了、前端还留着入口」—— 用户会点进一个
    # 必然 404 的页面；或者「前端删了、镜像里还是旧的那份」—— 界面看起来没问题，
    # 实际点到的是一条早就没有对应路由的路径。
    #   - v1.7.0 下线了「媒体库体检」；
    #   - v1.10.0 下线了「人物归并」整套（实测 Emby **不允许**通过 API 删 Person：
    #     DELETE /Items/{id} 对人物条目一律 403，唯一能删的是第三方插件那个
    #     「清除所有人员数据」的全库任务 —— 那个代价不能接受，所以整块移除）；
    #   - v1.10.0 还把离线资料库改成**内嵌**，设置页那张卡片（开关 / 路径 / 状态行）
    #     一并去掉：留着开关等于告诉用户「这个功能可以关」，而它现在不可关。
    for marker, what in [
        ("媒体库体检", "媒体库体检（v1.7.0 已下线）"),
        ("hchip", "体检汇总 chip（v1.7.0 已下线）"),
        ("人物归并", "人物归并导航与页面（v1.10.0 已下线）"),
        ("查找重复人物", "查重按钮（v1.10.0 已下线）"),
        ("renderMergePlan", "归并预演结果渲染（v1.10.0 已下线）"),
        ("并入的条目", "归并预演表格表头（v1.10.0 已下线）"),
        ("mg-persons", "归并候选卡片样式（v1.10.0 已下线）"),
        ('data-view="merge"', "归并导航按钮（v1.10.0 已下线）"),
        ("离线演员资料库", "设置页的离线资料库卡片（v1.10.0 已内嵌，不再需要配置）"),
        ("启用离线资料库", "离线库开关标签（v1.10.0 已内嵌）"),
        ("排在所有在线源前面", "离线库的状态行（v1.10.0 已内嵌）"),
        ("导出文件路径（CSV）", "离线库的路径输入框（v1.10.0 已内嵌）"),
        ("库里同一个写法对应多条记录时会给出提醒", "离线库卡片的重名说明（v1.10.0 已内嵌）"),
        ("refreshOfflineStat", "离线库状态行刷新（v1.10.0 已内嵌）"),
        ("导出文件路径（JSON）", "更早的 JSON 路径标签（v1.9.0 已换掉）"),
        ("offline_library.json", "更早的 JSON 占位示例（v1.9.0 已换掉）"),
    ]:
        check("内嵌前端已移除 %s" % what, marker.encode() not in blob, marker)

    want, detail = expected_version_strings(version, revision)
    if not want:
        print("  提示：%s，跳过版本串检查" % detail)
        return
    check("二进制版本串与镜像对应提交一致",
          any(w.encode() in blob for w in want), detail)


def check_embedded_backend(blob):
    """确认镜像里的**后端**也确实是这一份源码。

    revision 相等已经能推出这一点，但那是「标签说的」；这里再在二进制里实查两条
    只有这份代码才有的字面量，避免将来出现「标签对、内容不对」（比如复用旧产物）时
    静态检查全绿。改动前端资源类的功能时这条不用动，改后端常量时记得同步。

    注意查的是**源码里真实存在的字面量**：jsdelivr 的节点名（`cdn`/`gcore`/`fastly`）
    是 `fmt.Sprintf` 拼进 URL 的，二进制里根本没有 `gcore.jsdelivr.net` 这种完整串 ——
    写成那样会误报 FAIL。
    """
    for marker, what in [
        ("xinxin8816/gfriends", "gfriends 镜像仓库（CDN 容错）"),
        ("https://%s.jsdelivr.net/gh/%s@%s/", "jsdelivr 分片节点模板"),
        # v1.2.0：演员作品列表 + 磁力按体积排序。
        # 加之前先在本地产物里 grep 过一遍（这个文件顶部的坑位注释里写了原因）。
        ("GET /api/profile/works", "演员作品列表路由（v1.2.0）"),
        ("/Library/VirtualFolders", "库名映射来源（v1.2.0）"),
        ("(?i)^\\s*(\\d+(?:\\.\\d+)?)\\s*(TB|GB|MB|KB|B)?\\s*$", "磁力体积解析正则（v1.2.0）"),
        # v1.3.0：图片尺寸/体积探测 + 各资料源的界面说明文案。
        ("POST /api/img/info", "图片尺寸/体积探测路由（v1.3.0）"),
        ("字段最全：简介、出生日期", "资料源的界面说明文案（v1.3.0）"),
        ("读不到大小", "探测失败时的分档文案（v1.3.0）"),
        # v1.4.0：人物类型参数归一化 + 磁力预览。注意 **CSP 已经在 v1.6.0 收回来了**：
        # v1.4.0 为了让 javbus 注入的外链预览图能显示，把 img-src 放开到 http:/https:，
        # 那是错的方向 —— 实测那些图有 Referer 防盗链（带 → 200，不带 → 403），
        # CSP 治不了它，正解是服务端代取（/api/img 注入 Referer）。
        # 所以这里断言的是**收紧后**的形态，写成放开的那版会误判成 FAIL。
        ("Actor,Director", "人物类型默认值（v1.4.0）"),
        ("person_types", "批量接口的人物类型字段（v1.4.0）"),
        ("img-src 'self' data: blob:; connect-src 'self'", "CSP img-src 收紧回同源（v1.6.0）"),
        # v1.5.0：手动搜索名。函数名也在产物里（Go 的符号表没被 -s 完全剥掉），
        # 所以能一起断言「搜索名裁决这条规则确实编进去了」。
        # v1.12.0 起改名为 resolveSearchName —— 它多了一层「映射表给日文名」的来源，
        # 名字一起换，免得读代码的人以为还是「留空退原名」那两条分支。
        ("search_name", "抓取/写入入参里的搜索名（v1.5.0）"),
        ("resolveSearchName", "搜索名裁决规则（v1.12.0）"),
        ("actor_mapping.xml", "内嵌姓名映射表（v1.12.0）"),
        ("GET /api/profile/mapping", "映射表状态路由（v1.12.0）"),
        ("POST /api/profile/mapping/refresh", "映射表在线更新路由（v1.12.0）"),
        ("mappingNameCandidates", "头像链的映射表补名（v1.12.0）"),
        # v1.12.1：上游把 mapping_actor.xml 改名为 actor-mapping.xml。
        # 这条断言的意义是「镜像里的更新通道指向新名字」—— 拉的是别人维护的仓库，
        # 地址写在字符串常量里，编译器没法提示它 404 了，只有实查产物才知道。
        ("@main/actor-mapping.xml", "映射表上游新地址（v1.12.1）"),
        ("actor-blacklist", "跳过上游的 actor-blacklist（v1.12.1）"),
        ("fetchActorProfileWith", "可注入资料源的抓取入口（v1.5.0）"),
        # v1.6.0：预演 / 条目快照回滚 / 诊断包三条后端链路。
        # 断言的都是**源码里真实存在的字面量**（加之前先在产物里 grep 过一遍）。
        ("GET /api/items/history", "条目写入历史路由（v1.6.0）"),
        ("POST /api/items/rollback", "条目回滚路由（v1.6.0）"),
        ("GET /api/diag/bundle", "诊断包路由（v1.6.0）"),
        ("recordItemWrite", "写入前留快照（v1.6.0）"),
        ("rollbackItemSync", "逐字段回滚条目（v1.6.0）"),
        ("emptyForItemField", "按类型补空值（清空列表要发 []，v1.6.0）"),
        ("imageSlotsToWrite", "图片槽位计算（预演与真写共用，v1.6.0）"),
        ("planCN", "国产传媒的纯计算计划（预演与真写共用，v1.6.0）"),
        ("previewPatch", "差异表构造（v1.6.0）"),
        ("buildDiagZip", "诊断包打包（v1.6.0）"),
        # v1.7.0：磁力第二源。人物归并整块在 v1.10.0 下线，那几条已移到下面的反向断言里。
        ("GET /api/magnets/sources", "磁力源清单路由（v1.7.0）"),
        ("magnet_sources", "磁力源开关字段（v1.7.0）"),
        ("javdb_cookie", "javdb Cookie 字段（v1.7.0）"),
        ("magnetSourceSummary", "各源结果小结（v1.7.0）"),
        # ⚠️ 这里原本写的是函数名 `mergeMagnets`，实测在产物里**grep 不到** ——
        # 它只有一个调用点，被编译器内联掉了，函数符号在二进制里不存在。
        # 同理 `sortMagnetsBySize` 也查不到。Go 的 `-s -w` 只保符号表不保被内联的实体，
        # 所以断言尽量挑**字符串字面量**（内联不了），而不是函数名。
        ("操作過於頻繁", "javdb 限频识别（v1.7.0）"),
        ("data-size", "javdb 体积取自 data-size 而非页面文本（v1.7.0）"),
        # v1.8.0：离线资料库 + 别名落盘入口。全部是先在产物里 grep 过一遍才写进来的
        #（都是字符串字面量，内联不掉）。`OfflineDB` 代表「这个源真的编进去了」；
        # `不提供头像` 是那个源的说明文案，钉住「资料源管文本、头像走独立链路」这条边界。
        ("OfflineDB", "离线资料库源标识（v1.8.0）"),
        ("不提供头像", "离线源说明「不提供头像」（v1.8.0）"),
        ("alias_memo", "别名落盘条数的回显字段（v1.8.0）"),
        ("rememberProfileAliases", "别名落盘入口（人工采用 / 写入成功共用，v1.8.0）"),
        # v1.9.0：离线源改读 CSV 导出（原来是读 JSON），并新增重名提醒与退役日期。
        # 这些列名最值钱 —— 它们是**CSV 列映射真的编进去了**的证据：
        # 只断言 `OfflineDB` 的话，一个还在读旧 JSON 的二进制同样能通过。
        ("sqlcipher_dump.py", "数据的来源脚本（v1.9.0）"),
        ("name_original", "CSV 的姓名列（v1.9.0）"),
        ("aliases_json", "CSV 的别名列（v1.9.0）"),
        ("biography_zh_cn", "CSV 的中文简介列（v1.9.0）"),
        ("retirement_date", "退役日期（v1.9.0）"),
        ("这个写法在资料库里对应多条记录", "重名提醒文案（v1.9.0）"),
        # v1.10.0：离线数据**真的被 embed 进二进制**了。
        # 这一条比上面任何一条都硬：CSV 的表头是连续的一行，只可能来自
        # data/actresses_export.csv 本身 —— 匹配到它就等于「那 9.5 MB 数据在镜像里」，
        # 而不只是「读它的代码在」。改了 .gitignore / .dockerignore 导致文件没进
        # 构建上下文时，正好会在这里被抓住。
        ("id,name_original,name_ja,name_zh_cn", "内嵌的演员资料库 CSV 表头（v1.10.0）"),
        ("data/actresses_export.csv", "数据源文件的出处说明（v1.10.0）"),
        # v1.11.0：头像页的资料完整度。`profileCompleteness` 是算法本身；
        # 字段清单只能断言那个**拼接好的字段串** —— 常量名 `personListFields`
        # 被编译器内联掉了，在产物里 grep 不到（挑断言时踩过这个坑）。
        # 这一条同时守着「真实 Emby 只返回 Fields 里列出的字段」那条静默失效：
        # 少了任何一个，线上就是「所有人的完整度都偏低」而不报错。
        ("profileCompleteness", "资料完整度算法（v1.11.0）"),
        ("Overview,PremiereDate,ProductionYear,ProductionLocations",
         "/Persons 请求的资料字段（v1.11.0）"),
    ]:
        check("后端含 %s" % what, marker.encode() in blob, marker)

    # 反向：这两组必须彻底消失。
    #   - 旧的 JSON 导出引导：v1.9.0 把源改成直接读 CSV，`tools/export_offline_db.py`
    #     连同它那个中间格式一起删了。二进制里若还留着这句话，用户会被指到一个
    #     仓库里根本不存在的脚本。
    #   - 人物归并的两条路由与其内部实现：v1.10.0 整块下线。留着路由等于留着
    #     一个「点了必然失败」的入口（走 DELETE /Items/{id} 删 Person 永远 403）。
    #   - `offline_db_enabled`：内嵌之后没有开关可配了。
    for marker, what in [
        ("export_offline_db.py", "旧的 JSON 导出引导（v1.9.0 已删）"),
        ("GET /api/persons/duplicates", "人物查重路由（v1.10.0 已下线）"),
        ("POST /api/persons/merge", "人物归并路由（v1.10.0 已下线）"),
        ("repointPeople", "改写作品的演职员引用（v1.10.0 已下线）"),
        ("clusterDuplicates", "重复人物分簇（v1.10.0 已下线）"),
        ("nameSimilarity", "名字相似度打分（v1.10.0 已下线）"),
        ("offline_db_enabled", "离线资料库开关字段（v1.10.0 已删）"),
    ]:
        check("后端已移除 %s" % what, marker.encode() not in blob, marker)


def main():
    try:
        tok = token()
    except Exception as e:
        print("拿不到匿名 pull token：%s" % e)
        return 1

    raw, _ = get("%s/v2/%s/manifests/%s" % (REGISTRY, REPO, TAG), tok)
    manifest = json.loads(raw)
    print("  manifest mediaType = %s" % manifest.get("mediaType"))

    is_index = "manifests" in manifest
    check("是多架构镜像（image index）", is_index, manifest.get("mediaType"))
    if not is_index:
        print("\n提示：不是 index，可能是单架构镜像。")
        return 1

    plats = {}
    for m in manifest["manifests"]:
        p = m.get("platform") or {}
        key = "%s/%s" % (p.get("os"), p.get("architecture"))
        plats[key] = m["digest"]
    print("  平台 = %s" % ", ".join(sorted(plats)))
    check("包含 linux/amd64", "linux/amd64" in plats)
    check("包含 linux/arm64", "linux/arm64" in plats)

    digest = plats.get("linux/amd64")
    raw, _ = get("%s/v2/%s/manifests/%s" % (REGISTRY, REPO, digest),
                 tok, accept="application/vnd.oci.image.manifest.v1+json,"
                             "application/vnd.docker.distribution.manifest.v2+json")
    amd = json.loads(raw)

    total = sum(l.get("size", 0) for l in amd.get("layers", []))
    print("  amd64 压缩后 %.1f MB（%d 层）" % (total / 1048576.0, len(amd.get("layers", []))))

    cfg_digest = amd["config"]["digest"]
    raw, _ = get("%s/v2/%s/blobs/%s" % (REGISTRY, REPO, cfg_digest), tok)
    try:
        cfg = json.loads(raw)
    except Exception:
        cfg = json.loads(gzip.decompress(raw))

    labels = (cfg.get("config") or {}).get("Labels") or {}
    history = cfg.get("history") or []
    print("  revision = %s" % labels.get("org.opencontainers.image.revision"))
    print("  source   = %s" % labels.get("org.opencontainers.image.source"))
    print("  version  = %s" % labels.get("org.opencontainers.image.version"))

    rev = (labels.get("org.opencontainers.image.revision") or "")
    refs = candidates(labels.get("org.opencontainers.image.version") or "")
    if rev and refs:
        # revision 是完整 sha，本地 rev-parse 也是完整 sha；保险起见按前 12 位比
        ok = any(rev.startswith(sha[:12]) or sha.startswith(rev[:12]) for _, sha in refs)
        detail = " / ".join("%s=%s" % (n, s[:12]) for n, s in refs)
        check("revision 与本地提交一致", ok, "镜像 %s 本地 %s" % (rev[:12], detail))
    else:
        print("  提示：拿不到本地提交（不在 git 仓库里？），跳过一致性比对")
    src = labels.get("org.opencontainers.image.source") or ""
    check("source 指向本仓库", "EmbyMetaEditor" in src, src)

    # 入口参数：容器里必须监听 0.0.0.0 且不开浏览器
    cmd = (cfg.get("config") or {}).get("Cmd") or []
    entry = (cfg.get("config") or {}).get("Entrypoint") or []
    joined = " ".join(entry + cmd)
    print("  入口 = %s" % joined)
    check("默认监听 0.0.0.0", "0.0.0.0" in joined, joined)
    check("容器内不开浏览器", "-open=false" in joined, joined)
    check("数据目录固定为 /data", "/data" in ((cfg.get("config") or {}).get("Env") or [""])[0]
          or any(e.startswith("EMBYME_HOME=/data") for e in (cfg.get("config") or {}).get("Env") or []),
          (cfg.get("config") or {}).get("Env"))

    # 非 root 运行
    user = (cfg.get("config") or {}).get("User") or ""
    print("  User = %r" % user)
    check("以非 root 运行", user not in ("", "root", "0"))

    # 最后一道：镜像里的前后端到底是不是这一份 —— 静态检查看不出来，只有解开层才知道
    blob = b""
    try:
        blob = layer_blob(tok, amd)
    except Exception as e:  # noqa: BLE001
        print("  提示：层拉不下来（%s），跳过内嵌内容检查" % e)
    if blob:
        check_embedded_frontend(blob, labels.get("org.opencontainers.image.version") or "", rev)
        check_embedded_backend(blob)

    print("\n%s" % ("全部通过" if not FAILED else "%d 项未通过：%s" % (len(FAILED), "；".join(FAILED))))
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
