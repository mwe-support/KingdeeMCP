import asyncio, threading, time
from types import SimpleNamespace as NS
from contextlib import contextmanager
import pytest
from kingdee_mcp import dispatch as d, query_policy as qp, metrics, centers, permissions, mcp_lite


def test_normal():
    a=dict(form_id='BD_Material',field_keys='FID',order_string='FID DESC')
    qp.normalize(a,{})
    assert a['field_keys'].startswith('FMaterialId,') and a['order_string']=='FMaterialId DESC'
    a.update(order_string='FNumber ASC',field_keys='F_Custom')
    qp.normalize(a,dict(a))
    assert a['order_string']=='FNumber ASC' and a['field_keys']=='F_Custom'


@pytest.mark.parametrize('bad', [[],['abc,'],['1\' OR 1=1'],[None], ['a']*51, [' A']])
def test_invalid_batch(bad):
    a=dict(form_id='SAL_SaleOrder',field_keys='FID',bill_numbers=bad)
    with pytest.raises(ValueError):qp.normalize(a,dict(a))


def test_batch():
    sample=dict(form_id='SAL_SaleOrder',field_keys='FBillNo',bill_numbers=['销售-001','销售-002'])
    qp.normalize(sample,dict(sample))
    assert sample['filter_string']=="FBillNo IN ('销售-001','销售-002')"
    a=dict(form_id='PUR_PurchaseOrder',field_keys='FID',bill_numbers=['A-1','B','B'])
    qp.normalize(a,dict(a))
    assert a['filter_string']=="FBillNo IN ('A-1','B')" and 'bill_numbers' not in a
    for change in [dict(filter_string="FId=0"),dict(form_id="X"),dict(field_keys='A,,B')]:
        b=dict(form_id='PUR_PurchaseOrder',field_keys='FID',bill_numbers=['A-1','B'])
        b.update(change)
        with pytest.raises(ValueError):qp.normalize(b,dict(b))


def test_users_and_lanes():
    f=d.Fair(threading.BoundedSemaphore(4))
    assert f.acquire('u','heavy',0) and f.acquire('u','read',0)
    assert not f.acquire('u','read',.001) and not f.acquire('v','heavy',.001)
    assert f.acquire('v','read',0) and f.acquire('u','write',0)
    assert not f.acquire('z','write',.001)
    assert f.acquire('z','local',0)
    for u,l in [('u','heavy'),('u','read'),('v','read'),('u','write'),('z','local')]:f.release(u,l)
    assert not f.waiting and not f.users
    for name in permissions.MIGRATED_WRITE_TOOL_NAMES:
        assert d.category(name,{},permissions.is_write(name,{}))=='write'


def test_round_robin():
    f=d.Fair(threading.BoundedSemaphore(1))
    assert f.acquire('a','read',0)
    out=[]
    def worker(u):
        assert f.acquire(u,'read',1)
        out.append(u); f.release(u,'read')
    th=[threading.Thread(target=worker,args=(u,)) for u in 'aabb']
    for i,t in enumerate(th):
        t.start()
        for _ in range(200):
            with f.cv:
                if sum(map(len,f.waiting.values()))==i+1:break
            time.sleep(.001)
    f.release('a','read')
    for t in th:t.join()
    assert out==list('baba')


def test_reads():
    async def run():
        calls=[]
        async def get(a,c):
            calls.append(c)
            await asyncio.sleep(.01)
            return {'metadata':{'available':True},'data':[]}
        rd=qp.Reads()
        def cx(c='history',u='a',v=1,g='x'):
            return NS(grant=NS(family=g,client='c',access_hash='a',binding='b'),center_id=c,operator=u,
               kingdee_username='op',expected_user_id=1,binding_version=v,allowed_tools={'read'})
        def run1(c):return rd.call('kingdee_query_bills',{},c,get)
        r=await asyncio.gather(*[run1(c)for c in [cx(),cx(),cx('production'),cx(u='b'),cx(v=2),cx(g='y')]])
        assert len(calls)==5 and not rd.pending and r[0] is not r[1]
        await run1(cx()); assert len(calls)==6
        for _ in range(2):await rd.call('kingdee_get_fields',{},cx(),get)
        assert len(calls)==7
        for _ in range(2):await rd.call('kingdee_save_bill',{},cx(),get)
        assert len(calls)==9
    asyncio.run(run())


def test_cross_guard(monkeypatch):
    @contextmanager
    def connect():
        yield NS(execute=lambda sql, *args:NS(fetchone=lambda:(False,)))
    monkeypatch.setattr(d.ha_store,'enabled',lambda:True)
    monkeypatch.setattr(d.ha_store,'connect',connect)
    async def no(*a):raise AssertionError()
    with pytest.raises(d.GuardBusy):asyncio.run(d.execute('write',no,{},None))
    assert d.guard.get() is None


def test_timeout_release(monkeypatch):
    monkeypatch.setenv('MCP_TOOL_QUEUE_TIMEOUT_SECONDS','.02')
    b=centers.RequestBudget(1,{'history':NS(limit=1)})
    async def run():
        m={};metrics.current.set(m)
        async with b.slot('history'):
            with pytest.raises(TimeoutError):
                async with b.slot('history'):pass
        assert not b.waiters and m['rejected']=='api' and m['api_wait_ms']>=15
        async with b.slot('history'):pass
    asyncio.run(run())


def test_global_limit():
    async def run():
        b=centers.RequestBudget(3,dict(history=NS(limit=2),production=NS(limit=2)))
        async with b.slot('history'), b.slot('history'):
            assert not b.acquire('history')
            async with b.slot('production'):assert not b.acquire('production')
        assert not b.waiters
    asyncio.run(run())


def test_workflow_cooldown(monkeypatch):
    claims={}
    now=[1199]
    class Fake:
        def execute(self,sql,args=None):
            if 'clock_timestamp' in sql:result=(now[0],)
            elif 'claims' in sql:result=any(claims.get(ref,-1)>args[1] for ref in args[0])
            else:result=(True,)
            return NS(fetchone=lambda:result)
        def reserve(self,items):claims.update(items)
    @contextmanager
    def connect(write=False):
        assert write
        yield Fake()
    monkeypatch.setattr(d.ha_store,'enabled',lambda:True)
    monkeypatch.setattr(d.ha_store,'connect',connect)
    token=d.guard.set(Fake())
    try:
        assert d.claim_termination('a','1')
        now[0]+=2
        assert not d.claim_termination('a','1')
        assert d.claim_termination('b','1')
        now[0]+=600
        assert d.claim_termination('a','1')
    finally:d.guard.reset(token)


def test_material_invalid_sort():
    args=dict(form_id='BD_Material',field_keys='FMaterialId',order_string='FID DESC')
    with pytest.raises(ValueError,match='FMaterialId'):qp.normalize(args,dict(args))


def test_direct_scopes():
    async def run():
        rd=qp.Reads()
        cx=NS(grant=None,center_id='history',operator='x',kingdee_username='u',expected_user_id=1,binding_version=1,allowed_tools={'read'})
        calls=[]
        async def get(*a):
            calls.append(1)
            return {'metadata':{'available':True}}
        for header in ['first','first','second','second','','']:
            token=qp.scope.set(qp.request_scope({'Authorization':header}))
            try:await rd.call('kingdee_get_fields',{},cx,get)
            finally:qp.scope.reset(token)
        assert len(calls)==4
        assert qp.scope.get() is None and len(rd.metadata)==2
    asyncio.run(run())


def test_join_cancellation():
    async def run():
        rd=qp.Reads()
        cx=NS(grant=NS(family='a',client='c',access_hash='x',binding='b'),center_id='history',operator='x',
               kingdee_username='u',expected_user_id=1,binding_version=1,allowed_tools={'read'})
        async def wait(*a):await asyncio.sleep(60)
        def launch():return asyncio.create_task(rd.call('kingdee_query_bills',{},cx,wait))
        first=launch();second=launch()
        await asyncio.sleep(.01)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):await first
        with pytest.raises(TimeoutError):await second
        assert not rd.pending
    asyncio.run(run())
