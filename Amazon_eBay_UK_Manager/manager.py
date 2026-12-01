import os,json,gzip,time,re,base64,urllib.request,urllib.parse,urllib.error,threading,webbrowser
from pathlib import Path
from bottle import route,request,response,static_file,default_app
from cheroot import wsgi

# Extend the parser only inside this manager process; original scraper files stay intact.
from amazon import parsers as amazon_parsers
_original_details_rows = amazon_parsers._details_rows
def extended_details_rows(doc):
    out = _original_details_rows(doc)
    roots = doc.select('#productDetails_feature_div, #productDetails, #prodDetails, #productFactsDesktopExpander, #productOverview_feature_div, #productDetailsExpander, #productDetailsAccordion, [id^="productDetails_"], [id^="productFacts"]')
    excluded = {'asin','best_sellers_rank','customer_reviews','customer_reviews_rank','feedback'}
    def add(label,value):
        label=(label or '').strip().rstrip(':').strip()
        value=(value or '').strip()
        if label and value and len(label)<100 and amazon_parsers.snake(label) not in excluded:
            out.setdefault(label,value)
    for root in roots:
        for row in root.select('tr'):
            cells=row.find_all(['th','td'],recursive=False)
            if len(cells)==2: add(amazon_parsers.text(cells[0]),amazon_parsers.text(cells[1]))
        for grid in root.select('.a-fixed-left-grid'):
            cols=grid.select('.a-fixed-left-grid-col')
            if len(cols)==2: add(amazon_parsers.text(cols[0]),amazon_parsers.text(cols[1]))
        for dt in root.select('dt'):
            dd=dt.find_next_sibling('dd')
            if dd: add(amazon_parsers.text(dt),amazon_parsers.text(dd))
    return out
amazon_parsers._details_rows=extended_details_rows
_original_product_page=amazon_parsers.product_page
def extended_product_page(html_text,site):
    result=_original_product_page(html_text,site)
    doc=amazon_parsers.soup(html_text)
    info={}
    for name,selector in {'ingredients':'#ingredients, #ingredients_feature_div','safety_information':'#safetyInformation, #safetyInformation_feature_div','directions':'#directions, #directions_feature_div','important_information':'#importantInformation, #important-information','warranty_information':'#warranty, #warranty_feature_div'}.items():
        node=doc.select_one(selector)
        if node:
            value=amazon_parsers.text(node)
            if value: info[name]=value
    result['supplementary_information']=info
    return result
amazon_parsers.product_page=extended_product_page

import routes
import seller_oauth
import seller_operations
ROOT=Path(__file__).resolve().parent
print('eBay API first mode: temporary memory cache; no bulk database required')
lock=threading.RLock(); token=None; expiry=0
BASE='https://api.ebay.com'; TAX='/commerce/taxonomy/v1'
def call(path,params=None):
    global token,expiry
    with lock:
        if not token or time.time()>=expiry:
            a=os.environ.get('EBAY_CLIENT_ID'); b=os.environ.get('EBAY_CLIENT_SECRET')
            if not a or not b: raise ValueError('Configure eBay Production credentials')
            req=urllib.request.Request(BASE+'/identity/v1/oauth2/token',data=urllib.parse.urlencode({'grant_type':'client_credentials','scope':'https://api.ebay.com/oauth/api_scope'}).encode(),headers={'Authorization':'Basic '+base64.b64encode((a+':'+b).encode()).decode(),'Content-Type':'application/x-www-form-urlencoded'})
            with urllib.request.urlopen(req,timeout=60) as r: t=json.load(r)
            token=t['access_token']; expiry=time.time()+t['expires_in']-120
    req=urllib.request.Request(BASE+path+('?' + urllib.parse.urlencode(params) if params else ''),headers={'Authorization':'Bearer '+token,'Accept':'application/json'})
    for attempt in range(3):
        with lock: STATS['requests']+=1
        try:
            with urllib.request.urlopen(req,timeout=60) as r: b=r.read()
            break
        except urllib.error.HTTPError as exc:
            with lock: STATS['errors']+=1
            if exc.code not in (429,500,502,503,504) or attempt==2: raise ValueError('eBay API HTTP '+str(exc.code)+'; retry later or check credentials and API limits.')
            delay=exc.headers.get('Retry-After','')
            time.sleep(min(30,int(delay)) if delay.isdigit() else 2**attempt)
        except (urllib.error.URLError,TimeoutError):
            with lock: STATS['errors']+=1
            if attempt==2: raise ValueError('eBay API network request failed. Check internet connection.')
            time.sleep(2**attempt)
    return json.loads(gzip.decompress(b) if b.startswith(b'\x1f\x8b') else b)
CACHE={}
STATS={'requests':0,'cache_hits':0,'errors':0}
def cached(name,loader,refresh=False,ttl=86400):
    with lock:
        entry=CACHE.get(name)
        if entry and not refresh and time.monotonic()<entry[0]:
            STATS['cache_hits']+=1
            return entry[1]
        d=loader()
        if len(CACHE)>=256: CACHE.pop(next(iter(CACHE)))
        CACHE[name]=(time.monotonic()+ttl,d)
        return d
def tree(refresh=False): return cached('tree',lambda:call(TAX+'/get_default_category_tree_id',{'marketplace_id':'EBAY_GB'}),refresh)['categoryTreeId']
def tax(method='',params=None): return call(TAX+'/category_tree/'+str(tree())+('/'+method if method else ''),params)
def cid(v):
    v=str(v)
    if not v.isdigit(): raise ValueError('Invalid category ID')
    return v
def aspects(c,refresh=False):
    c=cid(c)
    return cached('aspects_'+c,lambda:tax('get_item_aspects_for_category',{'category_id':c}),refresh)
def conditions(c,refresh=False):
    c=cid(c)
    return cached('conditions_'+c,lambda:call('/sell/metadata/v1/marketplace/EBAY_GB/get_item_condition_policies',{'filter':'categoryIds:{'+c+'}'}),refresh)
ALIASES={'Brand':'brand_name brand','Model':'model_name model_number item_model_number model','Unit Quantity':'unit_count','Unit Type':'unit_count_type','Item Weight':'item_weight product_weight','Features':'other_special_features_of_the_product special_feature special_features features','Location':'target_use_body_part body_part','Main Purpose':'benefits product_benefits','Material':'material_type material','MPN':'manufacturer_part_number part_number mpn','Type':'product_type item_form','Suitable For':'recommended_uses_for_product suitable_for','Colour':'colour color','Number of Items':'number_of_items','Size':'size size_name','Country of Origin':'country_of_origin','Number in Pack':'number_in_pack number_of_pieces'}
ALIASES.update({'Formulation':'item_form formulation','Skin Type':'skin_type','Main Purpose':'benefits product_benefits','Body Area':'target_use_body_part use_for body_part recommended_uses_for_product','Location':'target_use_body_part use_for body_part','Scent':'scent_name scent','Volume':'item_volume volume','Size':'size size_name package_size_name','Features':'other_special_features_of_the_product special_feature special_features features material_features material_type_free','Type':'item_type_name product_type item_form','Manufacturer':'manufacturer','UPC':'upc','EAN':'ean','Ingredients':'ingredients'})
def norm(s): return re.sub(r'[^a-z0-9]+','_',str(s).lower()).strip('_')
def attributes(p):
    a={}
    def walk(d):
        for k,v in d.items():
            if isinstance(v,dict): walk(v)
            elif isinstance(v,(str,int,float)) and str(v).strip(): a[norm(k)]=str(v).strip()
            elif isinstance(v,list) and all(isinstance(x,str) for x in v): a[norm(k)]=', '.join(v)
    for k in ('overview','details','identifiers','specifications','measurements','item_details','features_and_specs','additional_details','product_information'):
        if isinstance(p.get(k),dict): walk(p[k])
    if isinstance(p.get('brand'),dict) and p['brand'].get('name'): a['brand']=p['brand']['name']
    for k,v in p.items():
        if v is not None and (k.startswith('Spec: ') or norm(k) in ('item_weight','unit_count','number_of_items','size')): a[norm(k.removeprefix('Spec: '))]=str(v)
    return a
def mapping(p,schema):
    a=attributes(p); out={}; missing=[]; review=[]
    for asp in schema.get('aspects',[]):
        n=asp['localizedAspectName']; con=asp.get('aspectConstraint',{}); v=next((a[k] for k in [norm(n)]+ALIASES.get(n,'').split() if a.get(k)), '')
        if n=='Main Purpose' and re.fullmatch(r'[a-z]+(?:_[a-z]+)+',v): v=v.replace('_',' ').title()
        if n=='Volume': v=re.sub(r'(?i)millilit(?:re|er)s?', 'ml',v)
        if n=='Features' and con.get('itemToAspectCardinality')=='MULTI':
            v='|'.join(dict.fromkeys(a[k] for k in [norm(n)]+ALIASES[n].split() if a.get(k)))
        if n in ('Unit Quantity','Unit Type'):
            m=re.fullmatch(r'(\d+(?:\.\d+)?)\s*(.*)',a.get('unit_count',''))
            if m:
                if n=='Unit Quantity': v=m[1].removesuffix('.0')
                elif m[2].lower() in ('count','pieces','unit','units'): v='Unit'
                elif m[2].lower() in ('ml','millilitre','millilitres','milliliter','milliliters'): v='ml'
                elif m[2].lower() in ('g','gram','grams'): v='g'
        allowed={norm(x['localizedValue']):x['localizedValue'] for x in asp.get('aspectValues',[])}
        if v and con.get('aspectMode')=='SELECTION_ONLY':
            parts=[v] if norm(v) in allowed or con.get('itemToAspectCardinality')!='MULTI' else re.split(r'[,;|]',v)
            if all(norm(x) in allowed for x in parts): v='|'.join(allowed[norm(x)] for x in parts)
            else: review.append({'field':n,'value':v,'reason':'Not a permitted selection'}); v=''
        if v and con.get('aspectMaxLength') and len(v)>con['aspectMaxLength']: review.append({'field':n,'value':v,'reason':'Too long'}); v=''
        if v: out['C:'+n]=v
        elif con.get('aspectRequired'): missing.append(n)
    return {'mapped':out,'missing_required':missing,'review':review,'source_attributes':a}
@route('/manager')
def manager():
    result=static_file('manager.html',root=str(ROOT))
    result.set_header('Cache-Control','no-store, no-cache, must-revalidate')
    return result
@route('/ebay-manager/<action>',method='POST')
def endpoint(action):
    response.content_type='application/json'; response.set_header('Cache-Control','no-store')
    try:
        p=request.json or {}; c=p.get('category_id'); q=p.get('q','')
        if action=='status':
            with lock: d={'mode':'Live eBay API','cache_entries':len(CACHE),**STATS}
        elif action=='tree': d={'categoryTreeId':tree(True)}
        elif action=='categories':
            data=cached('category_tree',lambda:tax(),bool(p.get('refresh')),604800)
            d={'categoryTreeVersion':data.get('categoryTreeVersion'),'rootCategoryNode':data.get('rootCategoryNode')}
        elif action=='subtree': d=cached('subtree_'+cid(c),lambda:tax('get_category_subtree',{'category_id':cid(c)}),bool(p.get('refresh')))
        elif action=='aspects': d=aspects(c,True)
        elif action=='conditions': d=conditions(c,True)
        elif action=='refresh':
            with lock: CACHE.clear()
            d={'message':'Temporary cache cleared. Next request retrieves live eBay data.'}
        elif action=='suggest':
            q=str(q).strip()
            if not q: raise ValueError('Enter a product title or category search term.')
            d=cached('suggest_'+q.lower(),lambda:tax('get_category_suggestions',{'q':q}),bool(p.get('refresh')))
        elif action=='map': d=mapping(p['product'],aspects(c,bool(p.get('refresh')))); d['conditions']=conditions(c,bool(p.get('refresh'))); d['category_id']=cid(c)
        else: raise ValueError('Unknown action')
        return json.dumps(d,ensure_ascii=False)
    except Exception as e:
        response.status=400; return json.dumps({'error':str(e)})
# Fixed, read-only diagnostic requests. Never accept arbitrary URLs or methods.
API_PROBES={
    'taxonomy':('app',TAX+'/get_default_category_tree_id',{'marketplace_id':'EBAY_GB'}),
    'metadata':('app','/sell/metadata/v1/marketplace/EBAY_GB/get_item_condition_policies',{'filter':'categoryIds:{9355}'}),
    'inventory':('seller','/sell/inventory/v1/inventory_item',{'limit':1}),
    'account':('seller','/sell/account/v1/fulfillment_policy',{'marketplace_id':'EBAY_GB'}),
    'fulfillment':('seller','/sell/fulfillment/v1/order',{'limit':1}),
    'analytics':('seller','/sell/analytics/v1/seller_standards_profile',{}),
    'marketing':('seller','/sell/marketing/v1/ad_campaign',{'limit':1}),
}
def probe_api(name):
    started=time.monotonic()
    try:
        kind,path,params=API_PROBES[name]
        if kind=='app':
            call(path,params)
        else:
            req=urllib.request.Request(BASE+path+('?' + urllib.parse.urlencode(params) if params else ''),headers={'Authorization':'Bearer '+seller_oauth.access_token(),'Accept':'application/json','X-EBAY-C-MARKETPLACE-ID':'EBAY_GB'})
            with urllib.request.urlopen(req,timeout=30) as res: json.load(res)
        return {'status':'available','detail':'Read request successful','elapsed_ms':round((time.monotonic()-started)*1000)}
    except urllib.error.HTTPError as exc:
        detail='HTTP '+str(exc.code)
        try:
            payload=json.loads(exc.read())
            if isinstance(payload,dict):
                errors=payload.get('errors',[])
                messages=[]
                for err in errors if isinstance(errors,list) else []:
                    if isinstance(err,dict):
                        messages.append(str(err.get('errorId',''))+' '+str(err.get('longMessage') or err.get('message') or ''))
                if messages: detail+=' | '+'; '.join(messages)[:800]
                elif payload.get('error_description'): detail+=' | '+str(payload['error_description'])[:500]
        except Exception:
            pass
        return {'status':{401:'authentication_required',403:'access_denied',409:'conflict',429:'rate_limited'}.get(exc.code,'failed'),'detail':detail}
    except ValueError as exc:
        return {'status':'authentication_required' if 'Connect to eBay' in str(exc) else 'failed','detail':str(exc)}
    except (urllib.error.URLError,TimeoutError):
        return {'status':'network_error','detail':'Network request failed or timed out'}
    except Exception:
        return {'status':'failed','detail':'Unexpected API response; check endpoint requirements'}
@route('/ebay-access/<name>',method='POST')
def access_probe(name):
    response.content_type='application/json'
    response.set_header('Cache-Control','no-store')
    if request.headers.get('Origin') not in ('http://localhost:8001','http://127.0.0.1:8001'):
        response.status=403
        return json.dumps({'status':'access_denied','detail':'Local dashboard origin required'})
    if name not in API_PROBES:
        response.status=400
        return json.dumps({'status':'failed','detail':'Unknown diagnostic'})
    return json.dumps(probe_api(name))

# Local business data only; eBay reference data remains live.
import sqlite3
from datetime import datetime, timezone
DATA_DIR=Path(os.environ.get('LOCALAPPDATA',str(Path.home())))/'Amazon_eBay_UK_Manager_Data'
DATA_DIR.mkdir(parents=True,exist_ok=True)
DB=DATA_DIR/'business.sqlite3'
def db_connect():
    return sqlite3.connect(DB,timeout=15)
def init_db():
    with db_connect() as db:
        db.execute('CREATE TABLE IF NOT EXISTS catalogue (asin TEXT PRIMARY KEY, payload TEXT NOT NULL, updated TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS catalogue_state (id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL)')
        db.execute('INSERT OR IGNORE INTO catalogue_state VALUES (1,0)')
        db.execute('CREATE TABLE IF NOT EXISTS activity (id INTEGER PRIMARY KEY, created TEXT NOT NULL, message TEXT NOT NULL)')
init_db()
def backup_db():
    folder=DATA_DIR/'backups'; folder.mkdir(exist_ok=True)
    target=folder/(datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')+'.sqlite3')
    with db_connect() as src, sqlite3.connect(target) as dst: src.backup(dst)
    return target.name
@route('/local-data/<action>',method='POST')
def local_data(action):
    response.content_type='application/json'
    response.set_header('Cache-Control','no-store')
    if request.headers.get('Origin') not in ('http://localhost:8001','http://127.0.0.1:8001'):
        response.status=403; return json.dumps({'error':'Local dashboard origin required'})
    try:
        # Read the full catalogue without Bottle's small JSON parser limit.
        if request.content_length > 100*1024*1024:
            raise ValueError('Catalogue request exceeds 100 MB')
        p=json.load(request.body)
        if not isinstance(p,dict): raise ValueError('Expected a JSON object')
        with db_connect() as db:
            if action=='load':
                db.execute('BEGIN')
                rev=db.execute('SELECT revision FROM catalogue_state WHERE id=1').fetchone()[0]
                return json.dumps({'revision':rev,'catalogue':{k:json.loads(v) for k,v in db.execute('SELECT asin,payload FROM catalogue')}})
            if action=='save':
                data=p.get('catalogue')
                if not isinstance(data,dict) or len(data)>20000 or any(not re.fullmatch(r'(?:[A-Za-z0-9]{10}|TEMU-[0-9]{1,20}(?:-[0-9]{1,20})?)',k) or not isinstance(v,dict) for k,v in data.items()):
                    raise ValueError('Invalid catalogue data')
                db.execute('BEGIN IMMEDIATE')
                rev=db.execute('SELECT revision FROM catalogue_state WHERE id=1').fetchone()[0]
                if p.get('revision')!=rev:
                    response.status=409; return json.dumps({'error':'Catalogue changed in another tab. Reload before saving.'})
                now=datetime.now(timezone.utc).isoformat()
                db.execute('DELETE FROM catalogue')
                db.executemany('INSERT INTO catalogue VALUES (?,?,?)',[(k,json.dumps(v,ensure_ascii=False),now) for k,v in data.items()])
                db.execute('UPDATE catalogue_state SET revision=revision+1 WHERE id=1')
                return json.dumps({'revision':rev+1,'count':len(data)})
            if action=='activity':
                msg=str(p.get('message',''))[:2000]
                db.execute('INSERT INTO activity(created,message) VALUES (?,?)',(datetime.now(timezone.utc).isoformat(),msg))
                return json.dumps({'saved':True})
            if action=='history':
                return json.dumps({'entries':db.execute('SELECT created,message FROM activity ORDER BY id DESC LIMIT 200').fetchall()})
            if action=='backup':
                return json.dumps({'backup':backup_db()})
            raise ValueError('Unknown local data action')
    except Exception as exc:
        response.status=400
        print('Local database error:',type(exc).__name__,str(exc),flush=True)
        return json.dumps({'error':type(exc).__name__+': '+str(exc) if isinstance(exc,(ValueError,sqlite3.Error)) else 'Local database operation failed ('+type(exc).__name__+'); see server console'})
try:
    if not any((DATA_DIR/'backups').glob(datetime.now(timezone.utc).strftime('%Y%m%d')+'*.sqlite3')):
        backup_db()
except Exception:
    print('Startup database backup failed; use manual backup in Settings.')



# One-time REST conversion of existing active listings. No create/publish/withdraw calls.
migration_lock=threading.Lock()
@route('/inventory-migration/<action>',method='POST')
def inventory_migration(action):
    response.content_type='application/json'
    response.set_header('Cache-Control','no-store')
    if request.headers.get('Origin') not in ('http://localhost:8001','http://127.0.0.1:8001'):
        response.status=403
        return json.dumps({'error':'Local dashboard origin required'})
    try:
        p=request.json or {}
        with db_connect() as db:
            exists=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ebay_listing_snapshot'").fetchone()
            row=db.execute('SELECT payload,updated FROM ebay_listing_snapshot WHERE id=1').fetchone() if exists else None
        saved=json.loads(row[0]) if row else []
        if action=='candidates':
            return json.dumps({'ids':[{'id':str(x['id']),'sku':x.get('sku'),'title':x.get('title'),'site':x.get('site'),'variations':x.get('variations')} for x in saved if x.get('id')], 'updated':row[1] if row else None})
        if action!='migrate' or p.get('confirmed') is not True:
            raise ValueError('Explicit migration confirmation required')
        ids=p.get('ids')
        if not isinstance(ids,list) or not 1<=len(ids)<=5 or any(not isinstance(x,str) or not re.fullmatch(r'[0-9]{9,15}',x) for x in ids) or len(set(ids))!=len(ids):
            raise ValueError('Select one to five distinct numeric listing IDs')
        if not migration_lock.acquire(blocking=False):
            raise ValueError('Migration already running')
        try:
            # Fresh REST inventory scan prevents re-migrating already managed listings.
            known={}
            offset=0
            while True:
                page=seller_operations.api('GET','/inventory/v1/inventory_item',params={'limit':50,'offset':offset})
                items=page.get('inventoryItems',[])
                for item in items:
                    pos=0
                    while True:
                        try:
                            offers=seller_operations.api('GET','/inventory/v1/offer',params={'sku':item['sku'],'limit':50,'offset':pos})
                        except urllib.error.HTTPError as exc:
                            if exc.code==404: break
                            raise
                        batch=offers.get('offers',[])
                        for offer in batch:
                            lid=str((offer.get('listing') or {}).get('listingId') or '')
                            if lid in ids:
                                known.setdefault(lid,[]).append(offer)
                        pos+=len(batch)
                        if not batch or (not offers.get('next') and pos>=offers.get('total',0)): break
                offset+=len(items)
                if not items or (not page.get('next') and offset>=page.get('total',0)): break
            results=[{'id':lid,'status':'already_managed','offers':known[lid]} for lid in ids if lid in known]
            pending=[lid for lid in ids if lid not in known]
            if pending:
                raw=seller_operations.api('POST','/inventory/v1/bulk_migrate_listing',{'requests':[{'listingId':lid} for lid in pending]})
                for lid in pending:
                    matches=[v for v in raw.get('responses',[]) if str(v.get('listingId',''))==lid]
                    if len(matches)!=1:
                        results.append({'id':lid,'status':'uncertain','message':'No unique response for listing ID; refresh inventory before retrying','raw':raw})
                        continue
                    result=matches[0]
                    entry={'id':lid,'status':'rejected','response':result}
                    if 200<=int(result.get('statusCode',0))<300:
                        entry['status']='accepted_unverified'
                        try:
                            pairs=result.get('inventoryItems',[])
                            verified=[]
                            for pair in pairs:
                                offer=seller_operations.api('GET','/inventory/v1/offer/'+seller_operations.ident(pair['offerId']))
                                item=seller_operations.api('GET','/inventory/v1/inventory_item/'+seller_operations.ident(pair['sku']))
                                if str((offer.get('listing') or {}).get('listingId'))!=lid or offer.get('status')!='PUBLISHED' or offer.get('marketplaceId')!='EBAY_GB' or offer.get('sku')!=pair['sku'] or item.get('sku')!=pair['sku']:
                                    raise ValueError('Readback did not match UK published listing')
                                verified.append({'offer':offer,'item':item})
                            if not verified: raise ValueError('No inventory pairs returned')
                            entry.update(status='verified',verified=verified)
                        except Exception as exc:
                            entry['message']='Migration accepted; readback incomplete: '+str(exc)
                    results.append(entry)
            return json.dumps({'results':results})
        finally:
            migration_lock.release()
    except Exception as exc:
        response.status=400
        return json.dumps({'error':str(exc)+'; if a migration request was submitted, refresh inventory before retrying'})

if __name__=='__main__':
    server=wsgi.Server(('127.0.0.1',8001),default_app(),numthreads=8)
    threading.Timer(2,lambda:webbrowser.open('http://127.0.0.1:8001/manager')).start()
    try: server.start()
    except KeyboardInterrupt: server.stop()
