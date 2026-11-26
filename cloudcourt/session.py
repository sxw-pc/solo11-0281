from .store import act,one

SCHEMA='''
CREATE TABLE IF NOT EXISTS nat_mappings(id TEXT PRIMARY KEY,block TEXT,tenant TEXT,gateway TEXT,generation INTEGER,inside_ip TEXT,inside_port INTEGER,outside_ip TEXT,outside_port INTEGER,dest_ip TEXT,dest_port INTEGER,protocol TEXT,status TEXT,opened_at INTEGER,expires INTEGER,last_seq INTEGER);
CREATE TABLE IF NOT EXISTS connection_states(id TEXT PRIMARY KEY,mapping TEXT,kind TEXT,at INTEGER,sequence INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS flow_receipts(id TEXT PRIMARY KEY,mapping TEXT,at INTEGER,bytes INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS mapping_conflicts(id TEXT PRIMARY KEY,existing_mapping TEXT,claimed_block TEXT,tenant TEXT,outside_ip TEXT,outside_port INTEGER,protocol TEXT,status TEXT);
'''
def run(db,x):return act(db,'session',x,handle)
def handle(db,x):
    op=x['op']
    if op=='open':
        block=one(db,'SELECT * FROM port_blocks WHERE id=?',(x['block'],))
        ip=one(db,'SELECT * FROM egress_ips WHERE ip=?',(block['ip'],)) if block else None
        conflict=one(db,"SELECT * FROM nat_mappings WHERE outside_ip=? AND outside_port=? AND protocol=? AND status IN ('active','fin_wait')",(x['outside_ip'],x['outside_port'],x['protocol']))
        if conflict:
            db.execute('INSERT INTO mapping_conflicts VALUES(?,?,?,?,?,?,?,?)',(x['id'],conflict['id'],x['block'],x['tenant'],x['outside_ip'],x['outside_port'],x['protocol'],'isolated'))
            return {'decision':'mapping_denied','conflict':conflict['id']}
        if not block or not ip or block['status'] not in ('guaranteed','loaned') or block['tenant']!=x['tenant'] or block['generation']!=ip['generation'] or block['ip']!=x['outside_ip'] or ip['status']!='active' or not block['first_port']<=x['outside_port']<=block['last_port'] or not x['at']<block['expires'] or x['expires']<=x['at']:
            return {'decision':'mapping_denied'}
        db.execute('INSERT INTO nat_mappings VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',(x['id'],block['id'],x['tenant'],ip['gateway'],ip['generation'],x['inside_ip'],x['inside_port'],x['outside_ip'],x['outside_port'],x['dest_ip'],x['dest_port'],x['protocol'],'active',x['at'],x['expires'],0))
        return {'decision':'mapping_active','outside_port':x['outside_port']}
    if op=='state':
        mapping=one(db,'SELECT * FROM nat_mappings WHERE id=?',(x['mapping'],))
        if not mapping or mapping['status'] not in ('active','fin_wait') or x['sequence']<=mapping['last_seq'] or x['at']<mapping['opened_at'] or x['generation']!=mapping['generation'] or x['kind'] not in ('FIN','RST'):
            return {'decision':'state_denied'}
        status='closed' if x['kind']=='RST' else 'fin_wait'
        db.execute('INSERT INTO connection_states VALUES(?,?,?,?,?,?)',(x['id'],mapping['id'],x['kind'],x['at'],x['sequence'],'accepted'))
        db.execute('UPDATE nat_mappings SET status=?,last_seq=? WHERE id=?',(status,x['sequence'],mapping['id']))
        return {'decision':'mapping_closed' if status=='closed' else 'mapping_draining'}
    if op=='finish':
        mapping=one(db,'SELECT * FROM nat_mappings WHERE id=?',(x['mapping'],))
        fin=one(db,"SELECT MAX(at) at FROM connection_states WHERE mapping=? AND kind='FIN'",(x['mapping'],))
        if not mapping or mapping['status']!='fin_wait' or fin['at'] is None or x['at']<fin['at']+x['wait'] or x['wait']<5:
            return {'decision':'finish_denied'}
        db.execute("UPDATE nat_mappings SET status='closed' WHERE id=?",(mapping['id'],))
        return {'decision':'mapping_closed'}
    if op=='flow':
        mapping=one(db,'SELECT * FROM nat_mappings WHERE id=?',(x['mapping'],))
        if not mapping or mapping['status']!='active' or x['at']<mapping['opened_at'] or x['at']>=mapping['expires'] or x['bytes']<0:
            return {'decision':'flow_denied'}
        db.execute('INSERT INTO flow_receipts VALUES(?,?,?,?,?)',(x['id'],mapping['id'],x['at'],x['bytes'],'accepted'))
        return {'decision':'flow_recorded'}
    if op=='renew':
        mapping=one(db,'SELECT * FROM nat_mappings WHERE id=?',(x['mapping'],))
        recent=one(db,'SELECT MAX(at) at FROM flow_receipts WHERE mapping=?',(x['mapping'],))
        ip=one(db,'SELECT * FROM egress_ips WHERE ip=?',(mapping['outside_ip'],)) if mapping else None
        if not mapping or not ip or ip['status']!='active' or ip['generation']!=mapping['generation'] or ip['gateway']!=mapping['gateway'] or mapping['status']!='active' or recent['at'] is None or x['at']-recent['at']>x['max_idle'] or x['expires']<=mapping['expires'] or x['at']>=mapping['expires']:
            return {'decision':'renew_denied'}
        db.execute('UPDATE nat_mappings SET expires=? WHERE id=?',(x['expires'],mapping['id']))
        return {'decision':'mapping_renewed'}
    return {'decision':'unknown_operation'}
