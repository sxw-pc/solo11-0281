from .store import act,one

SCHEMA='''
CREATE TABLE IF NOT EXISTS gateway_epochs(id TEXT PRIMARY KEY,ip TEXT,gateway TEXT,generation INTEGER,status TEXT,fence_receipt TEXT);
CREATE TABLE IF NOT EXISTS drain_plans(id TEXT PRIMARY KEY,ip TEXT,old_gateway TEXT,new_gateway TEXT,old_generation INTEGER,status TEXT,at INTEGER);
CREATE TABLE IF NOT EXISTS transfer_receipts(id TEXT PRIMARY KEY,plan TEXT,kind TEXT,gateway TEXT,at INTEGER,status TEXT);
'''
def run(db,x):return act(db,'handoff',x,handle)
def handle(db,x):
    op=x['op']
    if op=='plan':
        ip=one(db,'SELECT * FROM egress_ips WHERE ip=?',(x['ip'],))
        pending=one(db,"SELECT 1 FROM drain_plans WHERE ip=? AND status='planned'",(x['ip'],))
        if not ip or ip['status']!='active' or ip['gateway']!=x['old_gateway'] or ip['generation']!=x['generation'] or x['new_gateway']==x['old_gateway'] or pending:
            return {'decision':'handoff_denied'}
        db.execute('INSERT INTO drain_plans VALUES(?,?,?,?,?,?,?)',(x['id'],x['ip'],x['old_gateway'],x['new_gateway'],x['generation'],'planned',x['at']))
        return {'decision':'handoff_planned'}
    if op=='fence':
        plan=one(db,'SELECT * FROM drain_plans WHERE id=?',(x['plan'],))
        ip=one(db,'SELECT * FROM egress_ips WHERE ip=?',(plan['ip'],)) if plan else None
        if not plan or plan['status']!='planned' or not ip or ip['gateway']!=plan['old_gateway'] or ip['generation']!=plan['old_generation'] or x['gateway']!=plan['old_gateway'] or not x.get('receipt') or x['at']<plan['at']:
            return {'decision':'fence_denied'}
        db.execute('INSERT INTO gateway_epochs VALUES(?,?,?,?,?,?)',(x['id'],plan['ip'],plan['old_gateway'],plan['old_generation'],'fenced',x['receipt']))
        db.execute("UPDATE egress_ips SET status='fenced' WHERE ip=?",(plan['ip'],))
        db.execute("UPDATE port_blocks SET status='draining' WHERE ip=? AND generation=? AND status IN ('guaranteed','loaned')",(plan['ip'],plan['old_generation']))
        return {'decision':'old_gateway_fenced'}
    if op=='receipt':
        plan=one(db,'SELECT * FROM drain_plans WHERE id=?',(x['plan'],))
        if not plan or plan['status']!='planned' or x['kind']!='target_ready' or x['gateway']!=plan['new_gateway'] or x['at']<plan['at']:
            return {'decision':'receipt_denied'}
        db.execute('INSERT INTO transfer_receipts VALUES(?,?,?,?,?,?)',(x['id'],plan['id'],x['kind'],x['gateway'],x['at'],'accepted'))
        return {'decision':'target_ready'}
    if op=='promote':
        plan=one(db,'SELECT * FROM drain_plans WHERE id=?',(x['plan'],))
        fence=one(db,"SELECT 1 FROM gateway_epochs WHERE ip=? AND generation=? AND status='fenced'",(plan['ip'],plan['old_generation'])) if plan else None
        ready=one(db,"SELECT at FROM transfer_receipts WHERE plan=? AND kind='target_ready' AND status='accepted' ORDER BY at DESC LIMIT 1",(x['plan'],))
        if not plan or plan['status']!='planned' or not fence or not ready or x['at']<ready['at']:
            return {'decision':'promote_denied'}
        db.execute("UPDATE egress_ips SET gateway=?,generation=?,status='active' WHERE ip=? AND generation=?",(plan['new_gateway'],plan['old_generation']+1,plan['ip'],plan['old_generation']))
        db.execute("UPDATE drain_plans SET status='promoted' WHERE id=?",(plan['id'],))
        return {'decision':'new_gateway_active','generation':plan['old_generation']+1}
    if op=='complete':
        plan=one(db,'SELECT * FROM drain_plans WHERE id=?',(x['plan'],))
        if not plan or plan['status']!='promoted' or one(db,"SELECT 1 FROM nat_mappings WHERE outside_ip=? AND generation=? AND status IN ('active','fin_wait')",(plan['ip'],plan['old_generation'])) or one(db,"SELECT 1 FROM port_blocks WHERE ip=? AND generation=? AND status='draining'",(plan['ip'],plan['old_generation'])):
            return {'decision':'drain_incomplete'}
        db.execute("UPDATE drain_plans SET status='closed' WHERE id=?",(plan['id'],))
        return {'decision':'drain_complete'}
    return {'decision':'unknown_operation'}
