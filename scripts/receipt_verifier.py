"""Offline frozen-v1 audit of a caller-verified closed SQLite snapshot.
Use only a closed, quiescent, immutable copy with no SQLite sidecars. The caller
must establish snapshot provenance and exclude concurrent writers; hashes and
sidecar checks cannot prove this. Output directories must be private and stable:
the two exclusive files are not atomically published as a single transaction.
No network, fitting, recorder/service calls.
Consecutive receipt wall/monotonic residuals are diagnostic only; a wall
reversal with a provable receipt-before-final-attempt-end witness aborts. Sparse inputs
may abort when summary ranges are unavailable. Receipt/target ties follow existing SQL
cross-checks; disagreement aborts rather than selecting a fallback.
Fetch outcome multiset checks use retained scheduled-opportunity membership;
coordinated omissions from that membership cannot be independently disproved.
Cutoff t is BOOK_BATCH request end (paired response availability), not slot time.
"""
import sys
sys.dont_write_bytecode = True
import pathlib, sqlite3, json, hashlib, zlib, base64, datetime, math, subprocess
from decimal import Decimal as D
from collections import Counter
if not __debug__:
    raise RuntimeError('optimized Python is not supported')
import argparse, os
parser=argparse.ArgumentParser(description='Offline receipt-time research verification')
parser.add_argument('--closed-snapshot', required=True, action='store_true', help='attest DB is a closed, quiescent immutable copy with no concurrent writers')
parser.add_argument('--db', required=True, type=pathlib.Path)
parser.add_argument('--output', required=True, type=pathlib.Path)
parser.add_argument('--ledger', required=True, type=pathlib.Path)
args=parser.parse_args()
DB=args.db.resolve(strict=True)
if args.output.is_symlink() or args.ledger.is_symlink():
    raise ValueError('output symlink not allowed')
output=args.output.resolve()
ledger=args.ledger.resolve()
sidecars=[pathlib.Path(str(DB)+s) for s in ('-wal','-shm','-journal')]
if any(p.exists() for p in sidecars): raise ValueError('SQLite sidecar exists')
protected=[DB,*sidecars]
if output == ledger or output in protected or ledger in protected:
    raise ValueError('output aliases input or ledger')
if output.exists() or ledger.exists(): raise FileExistsError('output or ledger already exists')
REPO=pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0,str(REPO/'src'))
from polymarket_bot.recorder.research_timing import assess_receipt_timing
sha=lambda b:hashlib.sha256(b).hexdigest()
before=sha(DB.read_bytes())
c=sqlite3.connect(DB.as_uri()+'?mode=ro&immutable=1',uri=True);c.row_factory=sqlite3.Row
c.execute('pragma query_only=on')
assert c.execute('pragma query_only').fetchone()[0]==1
assert c.execute('pragma integrity_check').fetchone()[0]=='ok'
assert not c.execute('pragma foreign_key_check').fetchall()
def rows(t): return [dict(r) for r in c.execute('select * from '+t)]
anchors={r['anchor_id']:r for r in rows('clock_anchors')}
slots={r['slot_id']:r for r in rows('sample_slots')}
reqs={r['request_id']:r for r in rows('request_attempts')}
markets={r['market_id']:r for r in rows('markets')}
obs=rows('approximate_observations')
events=[dict(r,event=json.loads(r['detail_json'])) for r in rows('recorder_events')]
def unique_index(pairs, name):
    result={}
    for key,value in pairs:
        if key in result: raise ValueError('duplicate '+name+': '+str(key))
        result[key]=value
    return result
raws=unique_index(((r['event']['observation_id'],r) for r in events if r['event'].get('type')=='APPROXIMATE_RAW_RESPONSE'), 'raw')
fetches=unique_index(((oid,r) for r in events if r['event'].get('type')=='APPROXIMATE_FETCH' for oid in r['event']['observation_ids']), 'fetch')
if set(raws) != {o['observation_id'] for o in obs} or set(fetches) != {o['observation_id'] for o in obs}:
    raise ValueError('observation linkage mismatch')
# Monotonic timestamps are comparable only within a single process/run and market.
if len({r['run_id'] for r in slots.values()}) != 1 or len({r['market_id'] for r in slots.values()}) != 1:
    raise ValueError('mixed run or market')
if any(r['run_id'] not in {v['run_id'] for v in slots.values()} for r in anchors.values()):
    raise ValueError('mixed anchor run')
# One final provider attempt must own exactly one retained observation.
seen_attempts=set()
for event in events:
    fe=event['event']
    if fe.get('type')!='APPROXIMATE_FETCH': continue
    providers={a['provider'] for a in fe['request_attempts']}
    if providers!={o['provider'] for o in obs if o['observation_id'] in fe['observation_ids']}:
        raise ValueError('fetch provider mismatch')
    for provider in providers:
        attempts=[a for a in fe['request_attempts'] if a['provider']==provider]
        if len({a['attempt'] for a in attempts})!=len(attempts): raise ValueError('duplicate final attempt key')
        final=max(attempts,key=lambda a:a['attempt'])
        ordered=sorted(attempts,key=lambda a:a['attempt'])
        if (any(type(a['attempt']) is not int or type(a['started_mono_ns']) is not int or type(a['ended_mono_ns']) is not int or not 0 <= a['started_mono_ns'] <= a['ended_mono_ns'] for a in ordered)
            or [a['attempt'] for a in ordered] not in ([1],[1,2])
            or any(p['ended_mono_ns'] > a['started_mono_ns'] for p,a in zip(ordered,ordered[1:]))):
            raise ValueError('attempt chronology invalid')
        if len(ordered)==2 and ordered[0]['http_status']!=429 and ordered[0]['error_code'] not in ('TRANSPORT_TIMEOUT','TRANSPORT_ERROR'):
            raise ValueError('invalid retry trigger')
        key=(final['run_id'],final['opportunity_id'],provider,final['attempt'])
        if key in seen_attempts: raise ValueError('final attempt reused')
        seen_attempts.add(key)
        owned=[o for o in obs if o['observation_id'] in fe['observation_ids'] and o['provider']==provider]
        if len(owned)!=1: raise ValueError('final attempt observation mismatch')
        o=owned[0]
        if type(o['receipt_mono_ns']) is not int or final['ended_mono_ns'] > o['receipt_mono_ns']:
            raise ValueError('attempt chronology invalid')
        outcome=(fe['opportunity_id'],provider,o['observation_id'],o['receipt_mono_ns'],o['result'])
        if [tuple(x) for x in fe['evidence']['request_outcomes']].count(outcome)!=1:
            raise ValueError('attempt outcome mismatch')
        slot=slots[fe['slot_id']]
        if any(a[k]!=fe[k] or fe[k]!=slot[k] for a in attempts for k in ('slot_index','scheduled_us')):
            raise ValueError('attempt slot metadata mismatch')
        if any(a[k]!=fe[k] for a in attempts for k in ('run_id','market_id','slot_id','opportunity_id')):
            raise ValueError('attempt identity mismatch')
        if (fe['run_id'],fe['market_id'],fe['anchor_id']) != (slot['run_id'],slot['market_id'],slot['anchor_id']):
            raise ValueError('fetch slot identity mismatch')
        raw=raws[owned[0]['observation_id']]
        if owned[0]['run_id']!=fe['run_id'] or event['run_id']!=fe['run_id'] or raw['run_id']!=fe['run_id'] or event['market_id'] not in (None,fe['market_id']) or raw['market_id'] not in (None,fe['market_id']):
            raise ValueError('observation event identity mismatch')

by_id={o['observation_id']:o for o in obs}
fetch_by_op=unique_index(((e['event']['opportunity_id'],e['event']) for e in events if e['event'].get('type')=='APPROXIMATE_FETCH'), 'fetch opportunity')
for event in events:
    fe=event['event']
    if fe.get('type')!='APPROXIMATE_FETCH': continue
    try:
        inventory=fe['evidence']['observation_ids']
        completed=[op for op,_,status in fe['evidence']['scheduled_opportunities'] if status=='completed']
        expected_ids=[oid for op in completed for oid in fetch_by_op[op]['observation_ids']]
        if len(completed)!=len(set(completed)) or Counter(inventory)!=Counter(expected_ids):
            raise ValueError('fetch evidence outcome inventory mismatch')
        if len(inventory)!=len(set(inventory)) or not set(fe['observation_ids']) <= set(inventory):
            raise ValueError('fetch evidence outcome inventory mismatch')
        expected=Counter((fetches[oid]['event']['opportunity_id'],by_id[oid]['provider'],oid,by_id[oid]['receipt_mono_ns'],by_id[oid]['result']) for oid in inventory)
        actual=Counter(tuple(x) for x in fe['evidence']['request_outcomes'])
        expected_requests=Counter((x[0],x[1]) for x in expected.elements())
        if expected!=actual or expected_requests!=Counter(tuple(x) for x in fe['evidence']['expected_requests']):
            raise ValueError('fetch evidence outcome inventory mismatch')
    except (KeyError,TypeError,IndexError):
        raise ValueError('fetch evidence outcome inventory mismatch') from None

def decode(blob,size,codec):
    assert codec==1
    z=zlib.decompressobj();b=z.decompress(blob,10485761)
    assert z.eof and not z.unused_data and not z.unconsumed_tail and len(b)==size
    return b
# Inventory every retained provider's raw bytes, including non-feature providers.
clock_receipts=[]
clock_providers={'coinbase':('coinbase-ticker-v1','https://api.exchange.coinbase.com/products/BTC-USD/ticker'), 'kraken':('kraken-ticker-v1','https://api.kraken.com/0/public/Ticker?pair=XBTUSD&assetVersion=1')}
for o in obs:
    e=raws[o['observation_id']]['event']
    try:
        for k in ('run_id','provider','pair','quote_currency','parser_revision','source_timestamp_us','receipt_wall_us','receipt_mono_ns','raw_payload_hash','raw_payload_size','http_status','transport_type'):
            if e[k]!=o[k]: raise ValueError('raw inventory invalid')
        attempts=[a for a in fetches[o['observation_id']]['event']['request_attempts'] if a['provider']==o['provider']]
        final=max(attempts,key=lambda a:a['attempt'])
        transport_errors=('TRANSPORT_TIMEOUT','TRANSPORT_ERROR')
        if o['error_code'] in transport_errors or final['error_code'] in transport_errors:
            allowed=(o['error_code']==final['error_code'] or
                     (o['result']=='error' and final['error_code'] in transport_errors and
                      o['error_code'] in ('CLOCK_CONTEXT_UNAVAILABLE','DEADLINE_EXPIRED')))
            if (o['provider'] not in clock_providers or (o['parser_revision'],e['endpoint']) != clock_providers[o['provider']]
                or not allowed or final['http_status'] != o['http_status']
                or type(o['receipt_wall_us']) is not int):
                raise ValueError('unproven timeout clock path')
        if e['raw_complete'] is False:
            if o['result']!='error': raise ValueError('raw inventory invalid')
            if e['raw_z_base64'] is None:
                if not (e['raw_payload_size']==0 and e['raw_payload_hash']==sha(b'') and e['codec_version'] is None):
                    raise ValueError('raw inventory invalid')
            else:
                raw=decode(base64.b64decode(e['raw_z_base64'],validate=True),e['raw_payload_size'],e['codec_version'])
                if sha(raw)!=o['raw_payload_hash']: raise ValueError('raw inventory invalid')
            partial_http=(final['error_code'] in ('DEADLINE_EXPIRED','PAYLOAD_TOO_LARGE')
                          and (o['error_code'] in (final['error_code'],'CLOCK_CONTEXT_UNAVAILABLE')
                               or (final['attempt']==1 and final['http_status']==429 and o['error_code']=='DEADLINE_EXPIRED'))
                          and e['raw_z_base64'] is not None and o['http_status'] is not None)
            if partial_http and (o['provider'] not in clock_providers or
                    (o['parser_revision'],e['endpoint']) != clock_providers[o['provider']] or
                    final['http_status'] != o['http_status'] or type(o['receipt_wall_us']) is not int):
                raise ValueError('unproven partial response clock path')
            if final['error_code'] in transport_errors or partial_http:
                # These provider paths sample wall after the linked final attempt.
                clock_receipts.append((o['receipt_mono_ns'],o['receipt_wall_us'],final['ended_mono_ns']))
            continue
        if e['raw_complete'] is not True: raise ValueError('raw inventory invalid')
        raw=decode(base64.b64decode(e['raw_z_base64'],validate=True),e['raw_payload_size'],e['codec_version'])
        if sha(raw)!=o['raw_payload_hash']: raise ValueError('raw inventory invalid')
        if o['provider'] in clock_providers and (o['parser_revision'],e['endpoint']) == clock_providers[o['provider']]:
            attempts=[a for a in fetches[o['observation_id']]['event']['request_attempts'] if a['provider']==o['provider']]
            final=max(attempts,key=lambda a:a['attempt'])
            if type(o['receipt_mono_ns']) is not int or type(o['receipt_wall_us']) is not int or final['ended_mono_ns'] > o['receipt_mono_ns']:
                raise ValueError('attempt chronology invalid')
            clock_receipts.append((o['receipt_mono_ns'],o['receipt_wall_us'],final['ended_mono_ns']))
    except (KeyError,TypeError,ValueError,AssertionError,zlib.error) as exc:
        raise ValueError('raw inventory invalid') from exc

def dateus(s):
    d=datetime.datetime.fromisoformat(s.replace('Z','+00:00'))-datetime.datetime(1970,1,1,tzinfo=datetime.timezone.utc)
    return d.days*86400000000+d.seconds*1000000+d.microseconds
# Independent anchor formulas and matching retained /time response, not status alone.
for a in anchors.values():
    assert a['anchor_mono_ns']==(a['request_start_mono_ns']+a['request_end_mono_ns'])//2
    assert a['anchor_server_us']==a['server_seconds']*1000000
    assert a['uncertainty_us']==1000000+(a['request_end_mono_ns']-a['request_start_mono_ns']+1999)//2000
    rr=[r for r in reqs.values() if r['operation']=='CLOB_TIME' and r['run_id']==a['run_id'] and r['start_mono_ns']==a['request_start_mono_ns'] and r['end_mono_ns']==a['request_end_mono_ns']]
    assert len(rr)==1 and rr[0]['raw_complete']==1
    assert json.loads(decode(rr[0]['response_raw_z'],rr[0]['raw_size_bytes'],rr[0]['codec_version']))==a['server_seconds']
assert all(a['status']=='VALID' for a in anchors.values())
anchor_sequence=sorted(anchors.values(),key=lambda a:a['anchor_mono_ns'])
for p,a in zip(anchor_sequence,anchor_sequence[1:]):
    shift=a['anchor_server_us']-(p['anchor_server_us']+(a['anchor_mono_ns']-p['anchor_mono_ns'])//1000)
    assert abs(shift)<=p['uncertainty_us']+a['uncertainty_us']+1000000
    # Nominal projected clock intervals also overlap across calibration.
    assert abs(shift)<=p['uncertainty_us']+a['uncertainty_us']
# Wall reads occur after the corresponding monotonic reads; scheduling delays
# make duration residuals diagnostic only, but the wall reads have known order.
wall_duration_residuals=[(r['ended_wall_us']-r['started_wall_us'])-(r['end_mono_ns']-r['start_mono_ns'])//1000 for r in reqs.values()]
if any(r['ended_wall_us'] < r['started_wall_us'] for r in reqs.values()):
    raise ValueError('request wall monotonic contradiction')
# Authoritative retained Gamma metadata, including outcome-token order and window.
revisions={r['revision_id']:r for r in rows('market_revisions')}
for slot in slots.values():
    revision=revisions[slot['metadata_revision_id']]
    if (revision['run_id'],revision['market_id']) != (slot['run_id'],slot['market_id']):
        raise ValueError('slot revision identity mismatch')
for rev in revisions.values():
    g=json.loads(decode(rev['gamma_raw_z'],json.loads(rev['raw_sizes_json'])['gamma'],rev['codec_version']))
    m=markets[rev['market_id']]; gm=next(x for x in g.get('markets',[g]) if x['id']==m['market_id'])
    assert gm['conditionId']==m['condition_id'] and gm['slug']==m['slug']
    assert json.loads(gm['outcomes'])==['Up','Down']
    assert json.loads(gm['clobTokenIds'])==[m['up_token_id'],m['down_token_id']]
    assert dateus(gm['eventStartTime'])==m['window_start_us'] and dateus(gm['endDate'])==m['window_end_us']
def bounds(a,t):
    center=a['anchor_server_us']+(t-a['anchor_mono_ns'])//1000
    return [center-a['uncertainty_us'],center+a['uncertainty_us']]
def anchor_at(t): return max((a for a in anchors.values() if a['request_end_mono_ns']<=t),key=lambda a:a['request_end_mono_ns'])
comparisons=[]; checks=[]
def timing(source,start,receipt,cutoff,aid,run,market,link):
    a=anchors[aid];ca=anchor_at(cutoff);m=markets[market]
    rb=bounds(a,receipt);cb=bounds(ca,cutoff);rl,ru=rb;cl,cu=cb
    reasons=[]
    if receipt>cutoff: reasons.append('RECEIPT_AFTER_CUTOFF')
    age=max(receipt-a['anchor_mono_ns'],cutoff-ca['anchor_mono_ns'])
    clock=(a['run_id']==run==ca['run_id'] and a['status']==ca['status']=='VALID' and a['request_end_mono_ns']<=receipt and ca['request_end_mono_ns']<=cutoff)
    if not clock or age>120000000000: reasons.append('CLOCK_UNAVAILABLE')
    if max(ru-rl,cu-cl)>5000000: reasons.append('CLOCK_UNCERTAINTY_EXCESSIVE')
    elapsed=(cutoff-receipt)//1000
    if max(cl,rl+elapsed)>min(cu,ru+elapsed): reasons.append('CLOCK_RELATIONSHIP_INVALID')
    if source>ru or source>cu: reasons.append('DEFINITE_FUTURE_SOURCE')
    if cutoff-receipt>5000000000: reasons.append('STALE_RECEIPT')
    if receipt-start>5000000000: reasons.append('STALE_RESPONSE')
    if cu-source>5000000: reasons.append('STALE_SOURCE')
    if not (m['window_start_us']<=min(rl,cl,source) and max(ru,cu,source)<m['window_end_us']):reasons.append('MARKET_BOUNDARY')
    order='DEFINITE_FUTURE_SOURCE' if source>ru else 'SOURCE_ORDER_UNCERTAIN' if source>rl else 'SOURCE_NOT_AFTER_RECEIPT'
    v=assess_receipt_timing(run_id=run,receipt_run_id=run,source_us=source,request_started_mono_ns=start,receipt_mono_ns=receipt,cutoff_mono_ns=cutoff,receipt_bounds_us=rb,cutoff_bounds_us=cb,window_start_us=m['window_start_us'],window_end_us=m['window_end_us'],raw_present=True,raw_complete=True,clock_valid=clock,anchor_age_ns=age)
    assert sorted(v['reasons'])==sorted(reasons) and v['eligible']==(not reasons) and v['source_order']==order and list(v['source_age_bounds_us'])==[cl-source,cu-source]
    comparisons.append(v['eligible'])
    out=dict(link,source_us=source,request_start_mono_ns=start,receipt_mono_ns=receipt,cutoff_mono_ns=cutoff,receipt_anchor_id=aid,cutoff_anchor_id=ca['anchor_id'],receipt_bounds_us=rb,cutoff_bounds_us=cb,source_age_bounds_us=[cl-source,cu-source],receipt_age_ns=cutoff-receipt,response_duration_ns=receipt-start,anchor_age_ns=age,source_order=order,reasons=reasons,eligible=not reasons,validator_agrees=True)
    checks.append(out);return out
# Raw Coinbase independently parsed; error retained but never a successful candidate.
coin=[]; errors=[]
for o in obs:
    if o['provider']!='coinbase':continue
    er=raws[o['observation_id']];e=er['event']; f=fetches[o['observation_id']];fe=f['event']
    for k in ['run_id','provider','pair','parser_revision','source_timestamp_us','receipt_mono_ns','raw_payload_hash','raw_payload_size','http_status']: assert e[k]==o[k]
    assert e['endpoint']=='https://api.exchange.coinbase.com/products/BTC-USD/ticker'
    b=decode(base64.b64decode(e['raw_z_base64'],validate=True),e['raw_payload_size'],e['codec_version']) if e['raw_z_base64'] is not None else b''
    assert sha(b)==o['raw_payload_hash']
    attempts=[r for r in fe['request_attempts'] if r['provider']=='coinbase'];assert attempts
    if len({x['attempt'] for x in attempts}) != len(attempts): raise ValueError('duplicate final attempt key')
    ar=max(attempts,key=lambda x:x['attempt'])
    for attempt in attempts:
        if any(attempt[k]!=fe[k] or fe[k]!=slots[fe['slot_id']][k] for k in ('slot_index','scheduled_us')):
            raise ValueError('attempt slot metadata mismatch')
        if any(attempt[k]!=fe[k] for k in ('run_id','market_id','slot_id','opportunity_id')):
            raise ValueError('attempt identity mismatch')
    assert ar['run_id']==o['run_id']==fe['run_id']==er['run_id']==f['run_id'] and ar['opportunity_id']==fe['opportunity_id'] and ar['slot_id']==fe['slot_id']
    assert ar['market_id']==fe['market_id'] and f['market_id'] in (None,fe['market_id']) and slots[ar['slot_id']]['run_id']==o['run_id']
    assert ar['started_mono_ns']<=ar['ended_mono_ns']<=o['receipt_mono_ns']
    assert slots[ar['slot_id']]['market_id']==fe['market_id'] and slots[ar['slot_id']]['anchor_id']==fe['anchor_id']
    assert (fe['opportunity_id'],'coinbase',o['observation_id'],o['receipt_mono_ns'],o['result']) in [tuple(x) for x in fe['evidence']['request_outcomes']]
    if o['result']=='success' and (o['error_code'] is not None or o['http_status'] != 200 or ar['http_status'] != 200 or ar['error_code'] is not None):
        raise ValueError('successful coinbase attempt mismatch')
    link=dict(observation_id=o['observation_id'],raw_event_id=er['event_id'],raw_sha256=sha(b),fetch_event_id=f['event_id'],opportunity_id=fe['opportunity_id'],slot_id=fe['slot_id'])
    if o['result']!='success':
        try: payload=json.loads(b) if e['raw_complete'] else None
        except (ValueError,RecursionError,MemoryError): payload=None
        # ponytail: flat error preview only; inspect the verified raw body for full detail.
        if not isinstance(payload,dict) or any(isinstance(v,(dict,list)) for v in payload.values()):
            payload=None
        errors.append(dict(link,error=o['error_code'],http_status=o['http_status'],payload=payload));continue
    assert e['raw_complete'] is True
    payload=json.loads(b)
    assert o['pair']=='BTC/USD' and o['quote_currency']=='USD' and o['parser_revision']=='coinbase-ticker-v1'
    assert D(payload['price'])==D(o['price_text'])>0 and D(o['price_text']).is_finite()
    assert dateus(payload['time'])==o['source_timestamp_us']
    coin.append(dict(o,fetch=fe,attempt=ar,link=link))
coin.sort(key=lambda x:x['receipt_mono_ns'])
# The wall sample precedes receipt mono; final request end precedes its wall.
# Compare linked known-provider complete receipts and proven caught timeouts.
wall_deltas=[(o['receipt_wall_us']-p['receipt_wall_us'])-(o['receipt_mono_ns']-p['receipt_mono_ns'])//1000 for p,o in zip(coin,coin[1:])]
# Request end wall is also sampled after its monotonic end, even on failure.
later_walls=[(wall,end) for _,wall,end in clock_receipts]
later_walls.extend((r['ended_wall_us'],r['end_mono_ns']) for r in reqs.values())
for wall,end in later_walls:
    if any(mono < end and earlier_wall > wall for mono,earlier_wall,_ in clock_receipts):
        raise ValueError('receipt wall monotonic contradiction')
books=[];rejected_books=[]
book_rows=rows('book_observations')
batches={r['request_id']:r for r in reqs.values() if r['operation']=='BOOK_BATCH'}
if any(s['status']=='COMPLETE' and s['slot_id'] not in {r['slot_id'] for r in batches.values()} for s in slots.values()):
    raise ValueError('completed slot missing book request')
if any(s['reason'] in ('NO_VALID_BOOKS','BOOKS_CAPTURED') and s['slot_id'] not in {r['slot_id'] for r in batches.values()} for s in slots.values()):
    raise ValueError('recorded book slot missing book request')
if (len({r['slot_id'] for r in batches.values()}) != len(batches)
        or {b['request_id'] for b in book_rows} != set(batches)
        or any(len([b for b in book_rows if b['request_id']==rid]) != 2 for rid in batches)):
    raise ValueError('book request/observation mismatch')
for sid in sorted({b['slot_id'] for b in book_rows}):
    ss=slots[sid];m=markets[ss['market_id']]; pair=[b for b in book_rows if b['slot_id']==sid]
    assert len(pair)==2 and {b['outcome'] for b in pair}=={'UP','DOWN'}
    rr=reqs[pair[0]['request_id']];assert rr['operation']=='BOOK_BATCH' and rr['slot_id']==sid and rr['anchor_id']==ss['anchor_id'] and rr['run_id']==ss['run_id'] and rr['market_id']==ss['market_id']
    for b in pair:
        assert b['request_id']==rr['request_id'] and b['expected_token_id']==m['up_token_id' if b['outcome']=='UP' else 'down_token_id'] and b['expected_condition_id']==m['condition_id']
    if all(b['status']!='VALID' for b in pair) and rr['result']=='failure' and rr['raw_complete']==0:
        rejected_books.append(dict(slot_id=sid,request_id=rr['request_id'],reason='FAILED_INCOMPLETE_RAW',statuses={b['outcome']:b['status'] for b in pair},book_errors={b['outcome']:b['error_code'] for b in pair},request_result=rr['result'],request_error=rr['error_code'],raw_complete=rr['raw_complete'],raw_size_bytes=rr['raw_size_bytes']))
        continue
    if rr['result']!='success': raise ValueError('valid book request failed')
    assert rr['raw_complete']==1
    body=decode(rr['response_raw_z'],rr['raw_size_bytes'],rr['codec_version']);payload=json.loads(body)
    if not isinstance(payload,list) or len(payload)!=2 or {x['asset_id'] for x in payload}!={m['up_token_id'],m['down_token_id']}:
        raise ValueError('book raw token mismatch')
    for raw in payload:
        for side in ('bids','asks'):
            for level in raw[side]:
                price,size=D(level['price']),D(level['size'])
                if not price.is_finite() or not size.is_finite() or not (0<price<1 and size>0):
                    raise ValueError('invalid book level')
    bt=[]
    for b in pair:
        assert b['status']=='VALID' and b['request_id']==rr['request_id']
        token=m['up_token_id' if b['outcome']=='UP' else 'down_token_id']
        assert b['expected_token_id']==token and b['expected_condition_id']==m['condition_id']
        raw=next(x for x in payload if x['asset_id']==token)
        assert raw['market']==m['condition_id'] and int(raw['timestamp'])*1000==b['source_us'] and raw['hash']==b['book_hash']
        bid=max(D(x['price']) for x in raw['bids']);ask=min(D(x['price']) for x in raw['asks'])
        assert 0<bid<=ask<1 and bid==D(b['best_bid_text']) and ask==D(b['best_ask_text'])
        for side,price,col in [('bids',bid,'bid_size_text'),('asks',ask,'ask_size_text')]:
            size=sum(D(x['size']) for x in raw[side] if D(x['price'])==price);assert size>0 and size==D(b[col])
        mid=(bid+ask)/2;assert mid==D(b['midpoint_text'])
        bt.append(timing(b['source_us'],rr['start_mono_ns'],rr['end_mono_ns'],rr['end_mono_ns'],ss['anchor_id'],ss['run_id'],ss['market_id'],dict(slot_id=sid,outcome=b['outcome'],request_id=rr['request_id'],raw_sha256=sha(body),midpoint=str(mid))))
    up=next(b for b in pair if b['outcome']=='UP')
    books.append(dict(slot_id=sid,t=rr['end_mono_ns'],midpoint=up['midpoint_text'],timings=bt,eligible=all(b['eligible'] for b in bt)))
books.sort(key=lambda b:b['t'])
def spot_at(t):
    selected=next((o for o in reversed(coin) if o['receipt_mono_ns']<=t),None)
    # SQL independently checks exact row IDs, success-before-cutoff selection.
    sql=c.execute("select observation_id from approximate_observations where provider='coinbase' and result='success' and receipt_mono_ns<=? order by receipt_mono_ns desc,observation_id desc limit 1",(t,)).fetchone()
    assert (sql[0] if sql else None)==(selected['observation_id'] if selected else None)
    if selected is None:return None
    o=selected
    v=timing(o['source_timestamp_us'],o['attempt']['started_mono_ns'],o['receipt_mono_ns'],t,o['fetch']['anchor_id'],o['run_id'],o['fetch']['market_id'],o['link'])
    return dict(v,price=o['price_text'])
result=[]
for b in books:
    now=spot_at(b['t']);past=spot_at(b['t']-30000000000)
    fr=[]
    if now is None:fr.append('CURRENT_COINBASE_MISSING')
    elif not now['eligible']:fr+=['CURRENT_'+s for s in now['reasons']]
    if past is None:fr.append('PAST_COINBASE_MISSING')
    elif not past['eligible']:fr+=['PAST_'+s for s in past['reasons']]
    if not b['eligible']:fr.append('CURRENT_PAIRED_BOOK_REJECTED')
    target=next((q for q in books if b['t']+30000000000<=q['t']<=b['t']+32000000000),None)
    sql_target=c.execute("select b.slot_id, r.end_mono_ns, b.best_bid_text,b.best_ask_text from book_observations b join request_attempts r on r.request_id=b.request_id where b.outcome='UP' and b.status='VALID' and r.end_mono_ns between ? and ? order by r.end_mono_ns,b.slot_id limit 1",(b['t']+30000000000,b['t']+32000000000)).fetchone()
    assert (sql_target['slot_id'] if sql_target else None)==(target['slot_id'] if target else None)
    if target:
        assert target['t']-b['t']==sql_target['end_mono_ns']-b['t']
        assert D(target['midpoint'])==(D(sql_target['best_bid_text'])+D(sql_target['best_ask_text']))/2
    tr=[]
    if target is None:tr.append('TARGET_RECEIPT_MISSING_30_32S')
    elif not target['eligible']:tr.append('SELECTED_TARGET_PAIRED_BOOK_REJECTED')
    if not b['eligible']:tr.append('CURRENT_PAIRED_BOOK_REJECTED')
    result.append(dict(slot_id=b['slot_id'],t_mono_ns=b['t'],current_book=b,current_coinbase=now,past_cutoff_mono_ns=b['t']-30000000000,past_coinbase=past,feature_qualified=not fr,feature_reasons=fr,x_log_return=math.log(float(D(now['price'])/D(past['price']))) if not fr else None,target_slot_id=target['slot_id'] if target else None,target_offset_ns=target['t']-b['t'] if target else None,target_qualified=not tr,target_reasons=tr,y_up_midpoint_change=str(D(target['midpoint'])-D(b['midpoint'])) if not tr else None))
qualified=lambda key:[r['slot_id'] for r in result if r[key]]
summary=dict(candidate_rows=len(result),feature_qualified=len(qualified('feature_qualified')),target_qualified=len(qualified('target_qualified')),both_qualified=sum(r['feature_qualified'] and r['target_qualified'] for r in result),feature_row_ids=qualified('feature_qualified'),target_row_ids=qualified('target_qualified'),both_row_ids=[r['slot_id'] for r in result if r['feature_qualified'] and r['target_qualified']],feature_reasons=dict(Counter(s for r in result for s in r['feature_reasons'])),target_reasons=dict(Counter(s for r in result for s in r['target_reasons'])),timing_reason_counts=dict(Counter(s for r in checks for s in r['reasons'])),timing_source_orders=dict(Counter(r['source_order'] for r in checks)),validator_comparisons=len(comparisons),validator_mismatches=0)
# Report wall/monotonic differences, no clock repair or local-wall UTC assumption.
summary['successive_coinbase_wall_minus_mono_delta_us_range']=[min(wall_deltas),max(wall_deltas)]
summary['clock_interval_widths_us']=sorted({2*a['uncertainty_us'] for a in anchors.values()})
summary['coinbase_errors']=errors
summary['book_pair_timing_qualified']=sum(b['eligible'] for b in books)
summary['unique_coinbase_observations_used']=len({r['observation_id'] for r in checks if 'observation_id' in r})
summary['source_age_bounds_us_range']=[min(r['source_age_bounds_us'][0] for r in checks),max(r['source_age_bounds_us'][1] for r in checks)]
assert sha(DB.read_bytes())==before
report=dict(protocol='receipt-time-spot-v1',source_commit=subprocess.check_output(['git','rev-parse','HEAD'],cwd=REPO,text=True).strip(),database=str(DB),database_sha256_before=before,database_sha256_after=sha(DB.read_bytes()),query_only=True,cutoff_definition='t = request_attempts.end_mono_ns of received paired BOOK_BATCH; past cutoff=t-30s; target first valid identity/depth paired receipt in inclusive [t+30s,t+32s], then timing checks; no rescue/fallback',summary=summary,anchors=list(anchors.values()),rows=result,timing_checks=checks,example=next((r for r in result if r['feature_qualified'] and r['target_qualified']),None),limitations=['Nominal exchange UTC only; Coinbase offset independently uncalibrated. Negative lower source ages retained.','Research eligibility only; no PAPER/execution certification or physical source-order proof; no fit or score.','Counts are overlapping protocol windows, not independent samples.'],implementation_sha256=sha((REPO/'src/polymarket_bot/recorder/research_timing.py').read_bytes()),protocol_sha256=sha((REPO/'docs/research/receipt-time-spot-protocol-v1.md').read_bytes()))
report['request_wall_minus_mono_duration_us_range']=[min(wall_duration_residuals),max(wall_duration_residuals)]
report['excluded_provider_errors']=[dict(observation_id=o['observation_id'],provider=o['provider'],error_code=o['error_code'],http_status=o['http_status'],raw_complete=raws[o['observation_id']]['event']['raw_complete'],raw_size=o['raw_payload_size'],raw_sha256=o['raw_payload_hash']) for o in obs if o['result']=='error']
# Exclusive creation is the last operation; never replace existing artifacts.
created=[]
try:
    for path, payload in ((output, report), (ledger, rejected_books)):
        fd=os.open(path, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600)
        created.append(path)
        with os.fdopen(fd,'w') as f: f.write(json.dumps(payload,indent=2)+'\n')
except BaseException:
    for path in created: path.unlink(missing_ok=True)
    raise
path=output
print(json.dumps(summary,indent=2));print('ARTIFACT',path);print('EXAMPLE',json.dumps(report['example']))
