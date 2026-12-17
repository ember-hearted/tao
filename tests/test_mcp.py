import sys

from tao.runtime.mcp import connect

SERVER = """
import sys,json
for line in sys.stdin:
 req=json.loads(line)
 if "id" not in req:continue
 method=req["method"]
 if method=="initialize":data={"protocolVersion":req["params"]["protocolVersion"]}
 elif method=="tools/list":
  if not req["params"]:data={"tools":[{"name":"private"}],"nextCursor":"two"}
  else:data={"tools":[{"name":"echo","inputSchema":{"type":"object"}}]}
 else:data={"structuredContent":req["params"]["arguments"]}
 print(json.dumps({"jsonrpc":"2.0","id":req["id"],"result":data}),flush=True)
"""


async def test_mcp():
    async with connect(sys.executable, "-c", SERVER) as client:
        (tool,) = await client.tools({"echo": True})
        assert tool.name == "echo"
        assert await tool.execute({"hi": "tao"}, None) == {"hi": "tao"}
    assert client.process.returncode == 0
