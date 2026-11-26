from .store import act,one,many

SCHEMA='''
CREATE TABLE IF NOT EXISTS egress_ips(ip TEXT PRIMARY KEY,gateway TEXT,generation INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS port_blocks(id TEXT PRIMARY KEY,ip TEXT,first_port INTEGER,last_port INTEGER,tenant TEXT,generation INTEGER,expires INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS tenant_allocations(id TEXT PRIMARY KEY,tenant TEXT,ip TEXT,guaranteed INTEGER,at INTEGER,status TEXT);
'''
def run(db,x):return act(db,'pool',x,handle)
def handle(db,x):
    op=x['op']
    if op=='gateway':
        old=one(db,'SELECT * FROM egress_ips WHERE ip=?',(x['ip'],))
        if x['generation']<=0 or old and x['generation']<=old['generation']:return {'decision':'stale_gateway'}
        if old and one(db,"SELECT 1 FROM port_blocks WHERE ip=? AND status IN ('guaranteed','loaned','draining')",(x['ip'],)):
            return {'decision':'gateway_has_allocations'}
        db.execute('INSERT INTO egress_ips VALUES(?,?,?,?) ON CONFLICT(ip) DO UPDATE SET gateway=excluded.gateway,generation=excluded.generation,status=excluded.status',(x['ip'],x['gateway'],x['generation'],'active'))
        return {'decision':'gateway_active'}
    if op=='guarantee':
        ip=one(db,'SELECT * FROM egress_ips WHERE ip=?',(x['ip'],))
        total=one(db,"SELECT COALESCE(SUM(guaranteed),0) n FROM tenant_allocations WHERE ip=? AND status='active'",(x['ip'],))
        if not ip or ip['status']!='active' or x['ports']<=0 or total['n']+x['ports']>64512:return {'decision':'guarantee_denied'}
        db.execute('INSERT INTO tenant_allocations VALUES(?,?,?,?,?,?)',(x['id'],x['tenant'],x['ip'],x['ports'],x['at'],'active'))
        return {'decision':'tenant_guaranteed'}
    if op=='block':
        ip=one(db,'SELECT * FROM egress_ips WHERE ip=?',(x['ip'],))
        guarantee=one(db,"SELECT guaranteed FROM tenant_allocations WHERE tenant=? AND ip=? AND status='active' ORDER BY at DESC LIMIT 1",(x['tenant'],x['ip']))
        overlap=one(db,"SELECT 1 FROM port_blocks WHERE ip=? AND status IN ('guaranteed','loaned','draining','spare') AND first_port<=? AND last_port>=?",(x['ip'],x['last'],x['first']))
        allocated=one(db,"SELECT COALESCE(SUM(last_port-first_port+1),0) n FROM port_blocks WHERE tenant=? AND ip=? AND status IN ('guaranteed','draining')",(x['tenant'],x['ip']))
        if not ip or ip['status']!='active' or x['generation']!=ip['generation'] or not guarantee or x['first']<1024 or x['last']>65535 or x['last']<x['first'] or x['expires']<=x['at'] or overlap or allocated['n']+x['last']-x['first']+1>guarantee['guaranteed']:
            return {'decision':'block_denied'}
        db.execute('INSERT INTO port_blocks VALUES(?,?,?,?,?,?,?,?)',(x['id'],x['ip'],x['first'],x['last'],x['tenant'],x['generation'],x['expires'],'guaranteed'))
        return {'decision':'block_reserved','ports':x['last']-x['first']+1}
    if op=='release':
        block=one(db,'SELECT * FROM port_blocks WHERE id=?',(x['block'],))
        if not block or block['status'] not in ('guaranteed','draining') or one(db,"SELECT 1 FROM nat_mappings WHERE block=? AND status IN ('active','fin_wait')",(x['block'],)):
            return {'decision':'release_denied'}
        db.execute("UPDATE port_blocks SET status='released' WHERE id=?",(x['block'],))
        return {'decision':'block_released'}
    if op=='loan':
        block=one(db,'SELECT * FROM port_blocks WHERE id=?',(x['block'],))
        ip=one(db,'SELECT * FROM egress_ips WHERE ip=?',(block['ip'],)) if block else None
        if not block or not ip or ip['generation']!=block['generation'] or ip['status']!='active' or block['status']!='spare' or x['expires']>block['expires'] or x['expires']<=x['at']:
            return {'decision':'loan_denied'}
        db.execute("UPDATE port_blocks SET status='loaned',tenant=?,expires=? WHERE id=?",(x['borrower'],x['expires'],x['block']))
        return {'decision':'block_loaned'}
    if op=='spare':
        ip=one(db,'SELECT * FROM egress_ips WHERE ip=?',(x['ip'],))
        overlap=one(db,"SELECT 1 FROM port_blocks WHERE ip=? AND status IN ('guaranteed','loaned','draining','spare') AND first_port<=? AND last_port>=?",(x['ip'],x['last'],x['first']))
        if not ip or ip['status']!='active' or x['generation']!=ip['generation'] or x['first']<1024 or x['last']>65535 or x['last']<x['first'] or x['expires']<=x['at'] or overlap:
            return {'decision':'spare_denied'}
        db.execute('INSERT INTO port_blocks VALUES(?,?,?,?,?,?,?,?)',(x['id'],x['ip'],x['first'],x['last'],None,x['generation'],x['expires'],'spare'))
        return {'decision':'spare_reserved'}
    if op=='return_loan':
        block=one(db,'SELECT * FROM port_blocks WHERE id=?',(x['block'],))
        if not block or block['status']!='loaned' or one(db,"SELECT 1 FROM nat_mappings WHERE block=? AND status IN ('active','fin_wait')",(x['block'],)):
            return {'decision':'return_denied'}
        db.execute("UPDATE port_blocks SET status='spare',tenant=NULL WHERE id=?",(x['block'],))
        return {'decision':'loan_returned'}
    return {'decision':'unknown_operation'}
