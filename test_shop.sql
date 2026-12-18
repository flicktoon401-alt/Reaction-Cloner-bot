-- Run in a disposable Postgres database after supabase_schema.sql.
-- All test data is rolled back.
begin;
insert into worker_bots(token,owner_id,bot_username,shop_id,shop_consent_at,shop_approved)
values ('991:fake',40,'TestBot',991,now(),true),
       ('992:fake',41,'OwnBot',992,now(),true),
       ('993:fake',40,'PrivateBot',null,null,false),
       ('994:fake',40,'UnapprovedBot',994,now(),false),
       ('995:fake',40,'OfflineBot',995,now(),true);
insert into worker_bots(token,owner_id,bot_username,shop_id,shop_consent_at,shop_approved)
select n||':test',40,'TestBot'||n,n,now(),true from generate_series(1001,2501) n;
set local role service_role;
update shop_offer set enabled=true,stars=50,days=30;
do $$
declare
    live bigint[] := array[991,992,993,994];
    ref uuid;
    old_end timestamptz;
    pid integer;
begin
    assert not shop_enroll(993,41,false);
    assert shop_enroll(993,40,false);
    assert not shop_enroll(993,40,true);
    assert shop_count(41,live)=1;
    assert shop_count(41,array(select generate_series(1001,2501)))=1501;
    assert not shop_withdraw(991,41);
    assert shop_withdraw(994,40);
    assert shop_reaction(991,-123) is null;
    insert into shop_orders(manager_id,buyer_id,stars,days) values (11,41,50,30) returning reference into ref;
    assert not shop_reserve(ref,42,11,50,'a',live);
    assert not shop_reserve(ref,41,12,50,'a',live);
    assert not shop_reserve(ref,41,11,51,'a',live);
    assert shop_reserve(ref,41,11,50,'a',live);
    assert shop_reserve(ref,41,11,50,'a',live);
    assert not shop_reserve(ref,41,11,50,'b',live);
    assert shop_count(41,live)=0;
    assert not shop_withdraw(991,40);
    assert shop_settle(ref,41,11,49,'ch')='refund';
    assert shop_settle(ref,41,11,50,'ch')='paid';
    assert shop_settle(ref,41,11,50,'ch')='duplicate';
    assert shop_settle(ref,41,11,50,'different')='refund';
    update shop_passes set chat_id=-123,emoji='🔥' where worker_id=991
        returning id,expires_at into pid,old_end;
    assert old_end=now()+interval '30 days';
    assert shop_reaction(991,-123)='🔥';
    assert shop_reaction(991,-124) is null;
    assert shop_reaction(992,-123) is null;
    update shop_offer set stars=80,days=7;
    insert into shop_orders(manager_id,buyer_id,renew_worker,stars,days)
        values (11,41,991,50,30) returning reference into ref;
    assert not shop_reserve(ref,41,11,50,'b',live);
    insert into shop_orders(manager_id,buyer_id,renew_worker,stars,days)
        values (11,42,991,80,7) returning reference into ref;
    assert not shop_reserve(ref,42,11,80,'b',live);
    insert into shop_orders(manager_id,buyer_id,renew_worker,stars,days)
        values (11,41,991,80,7) returning reference into ref;
    assert shop_reserve(ref,41,11,80,'b',live);
    assert shop_settle(ref,41,11,80,'early')='paid';
    assert (select expires_at from shop_passes where id=pid)=old_end+interval '7 days';
    update shop_passes set expires_at=now()-interval '20 days' where id=pid;
    assert shop_reaction(991,-123) is null;
    assert shop_count(41,live)=0;
    assert not shop_withdraw(991,40);
    insert into shop_orders(manager_id,buyer_id,renew_worker,stars,days)
        values (11,41,991,80,7) returning reference into ref;
    assert shop_reserve(ref,41,11,80,'c',live);
    assert shop_settle(ref,41,11,80,'late')='paid';
    assert shop_settle(ref,41,11,80,'late')='duplicate';
    assert (select expires_at from shop_passes where id=pid and worker_id=991 and chat_id=-123)
        =now()+interval '7 days';
    assert shop_reaction(991,-123)='🔥';
    assert shop_refund(41,11,'late');
    assert not shop_refund(41,11,'late');
    assert shop_reaction(991,-123) is null;
    assert not has_function_privilege('anon','shop_settle(uuid,bigint,bigint,integer,text)','execute');
    assert not has_table_privilege('authenticated','shop_passes','select');
end;
$$;
rollback;
