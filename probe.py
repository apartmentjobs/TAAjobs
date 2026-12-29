import json,re,sys,asyncio
from playwright.async_api import async_playwright
ATS=['myworkdayjobs','icims','greenhouse','lever.co','ultipro','ukg','paylocity','paycomonline','paycom','adp.com','paycor','bamboohr','jazzhr','applytojob','workable','smartrecruiters','indeed.com','linkedin.com/jobs','dayforce','successfactors','taleo','oraclecloud','jobvite','breezy','rippling','applicantpro','isolvedhire','careerplug','hireology','talentreef','teamtailor','recruitee','zohorecruit','gusto','apploi','hiringthing','clearcompany','recruiterbox','trinethire','paychex','pinpointhq','hirebridge','ziprecruiter','glassdoor','manatal','jobdiva','theapplicantmanager','hrmdirect','applicantstack','newtonsoftware','silkroad','csod','cornerstone','ceipal','bullhorn','crelate','jobscore','eddy','gem.com','ashbyhq','dover','homebase','workstream','fountain','harri','snagajob','hireright','employinc','paradox']
cos=[c for c in json.load(open('data/jobs.json'))['companies'] if not c['live']]
sem=asyncio.Semaphore(12);out=[]
async def one(b,c):
  async with sem:
    r={'name':c['name'],'side':c['side'],'page':c['page']}
    try:
      pg=await b.new_page();await pg.goto(c['page'],timeout=25000,wait_until='domcontentloaded');await pg.wait_for_timeout(3000)
      urls=await pg.evaluate("()=>[...document.querySelectorAll('a[href],iframe[src],script[src]')].map(e=>e.href||e.src)")
      txt=(await pg.inner_text('body'))[:20000].lower()
      hits=sorted({a for u in urls for a in ATS if a in u.lower()})
      r['ats']=hits;r['ats_urls']=sorted({u for u in urls if any(a in u.lower() for a in ATS)})[:5]
      r['mailto']=any(u.startswith('mailto:') for u in urls) and bool(re.search(r'resume|apply|career|job',txt))
      r['no_openings']=bool(re.search(r'no (current )?(open|job) (positions|openings)|no openings|not currently hiring|check back',txt))
      r['pdf']=sum(1 for u in urls if u.lower().endswith('.pdf'))
      r['joblinks']=len([u for u in urls if re.search(r'/(job|jobs|career|careers|position|positions|opening|openings)/[^/?#]{4,}',u.lower())])
      r['final']=pg.url;await pg.close()
    except Exception as e: r['err']=str(e)[:120]
    out.append(r)
async def main():
  async with async_playwright() as p:
    b=await p.chromium.launch();await asyncio.gather(*[one(b,c) for c in cos]);await b.close()
  json.dump(out,open('probe.json','w'),indent=1)
asyncio.run(main())
