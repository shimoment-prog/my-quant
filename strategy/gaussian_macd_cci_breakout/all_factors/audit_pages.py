"""Offline assertions on embedded data, report navigation and chart indicators."""

import re
import json
import subprocess
from pathlib import Path

OUT = Path(__file__).resolve().parent / "results"


def script(name):
    page = (OUT / (name + ".html")).read_text()
    js = page.split("<script>")[-1].split("</script>")[0]
    for link in re.findall(r'href="([^"#]+)(?:#[^"]*)?"', page.split("<script>")[0]):
        if not link.startswith(("http", "data:")):
            assert (OUT / link).is_file(), link
    subprocess.run(["node", "--check"], input=js, text=True, check=True)
    return js, re.findall(r' id="([^"]+)"', page.split("<script>")[0])


def main():
    trades, _ = script("trades")
    check = (
        trades.split("const host=")[0]
        + """
let total=0;
for (const g of groups) {
 compute(g);
 if (ledger[g.id].length!==g.trades+g.open)throw Error(g.id);
 total+=ledger[g.id].length;
}
console.log('Verified ledger rows',total,'across',groups.length,'groups');
"""
    )
    subprocess.run(["node"], input=check, text=True, check=True)
    page, ids = script("index")
    stats = json.loads((OUT / "stats.json").read_text())
    mock = """
const els=Object.fromEntries(IDS.map(id=>[id,{children:[],dataset:{},value:'',checked:false,add(x){this.children.push(x)},appendChild(x){this.children.push(x)},clientWidth:0}]));
const document={getElementById:k=>els[k],createElement:()=>({dataset:{},setAttribute(){}})};
function Option(t,v){this.value=v}
const window={},location={hash:''},matchMedia=()=>({});
""".replace("IDS", json.dumps(ids))
    tests = """
const verify=require('node:assert/strict');
verify.equal(nRows,419904);
verify.equal(filtered.length,nRows);
verify.equal(columns.id[filtered[0]],+focus[1].id);
verify.equal(current.id,focus[0].id);
els.tabs.children[1].onclick();
verify.equal(els.detail.href,'trades.html#'+focus[1].id);
els.every.checked=true;els.win.value='50';refresh();
verify.equal(filtered.length,NUM50);
verify.equal(columns.id[filtered[0]],+focus[0].id);
els.reset.onclick();els.old.value='30824';refresh();verify.equal(filtered.length,9);
els.di.value='15';els.adx.value='30';refresh();verify.equal(filtered.length,1);
els.reset.onclick();
els.head.onclick({target:{dataset:{sort:'wr'}}});
verify.equal(at(filtered[0]).wr,Math.max(...focus.map(f=>at(f.row).wr)));
console.log('Verified all rows, paired references, ranking, filters and ledger links');
""".replace("NUM50", str(stats["total"]["win_rate_50_all_years"]))
    res = subprocess.run(
        ["node"], input=mock + page + tests, text=True, capture_output=True
    )
    print(res.stdout, res.stderr[-1000:])
    assert res.returncode == 0


if __name__ == "__main__":
    main()
