# receivables 本地业务处理

本项目保存业务原始记录、版本及可核对的处理历史，命令入口通过 JSON 参数调用领域操作。现有业务模块位于 receivables/，测试位于 tests/。数据文件与运行输出放在工作目录之外或 var/ 中。

## 运行环境

Python 3.11 及以上、SQLite、Node.js 与 Playwright 1.56.1。Docker 镜像固定到含 Chromium 的官方 Playwright 镜像摘要，Node.js 依赖由 package-lock.json 锁定。项目不包含生产账号或真实用户数据。先执行 docker build -t receivables-local .，之后 docker run --rm --network none receivables-local；依赖在构建阶段准备，正式测试与演示不需要公网。

## 测试与语法检查

python3 -m unittest discover -s tests -v
python3 -m compileall -q receivables lab tests

## 现有操作示例

python3 -m receivables demo
python3 -m receivables --db book.sqlite3 run request.json
python3 -m receivables verify statement.json
python3 -m unittest discover -s tests -v
python3 -m compileall -q receivables

## 本地来源

lab/ 提供独立的合作方协议或合成文档发生器，不连接生产服务。协议、样本含义和操作见 docs/来源协议.md。运行 python3 -m lab.demo 可查看来源行为，python3 -m lab.check 依次执行测试、语法检查、业务演示和来源演示。HTTP 服务默认绑定回环地址，测试使用自动分配端口并在结束时清理。

## 函证门户填报

冻结对账结果经真实浏览器逐行填报到本地客户函证门户，提交结果不明时经门户查询页核实原申请号，回执关联回冻结数据。动作入口为 filing.prepare / confirm / run / resume / query / get，演练见 python3 -m lab.filing_drill，说明见 docs/函证填报.md。
