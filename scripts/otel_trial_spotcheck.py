import json,re,sys
sys.path.insert(0,'scripts'); import grail_query as g
from otel_trial_execute import has_values
rows=[r for r in json.load(open('out/otel-trial/execute.json')) if r['status']=='EMPTY' and 'dt.' not in r['query']]
ok=0
for r in rows:
    q=re.sub(r'(==\s*)"[^"]*"', r'\1"a"', r['query'])
    for v in ('idle','user','system','iowait','sda','eth0','/','/var','ext4','0','1'):
        pass
    res=g.query(q,'now()-30m'); hv='result' in res and has_values(res['result']['records'])
    ok+=hv
    if not hv: print('STILL EMPTY:', r['title'], '|', q[:180].replace('\n',' '))
print(f'{ok}/{len(rows)} return data once the label values match the stand-in data')
