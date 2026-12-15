"""Optional browser regression with mocked Strategy status. No save or DB connection."""
import sys
from playwright.sync_api import sync_playwright
url=sys.argv[1].rstrip('/') if len(sys.argv)>1 else 'http://127.0.0.1:8000'
with sync_playwright() as p:
    browser=p.chromium.launch();page=browser.new_page()
    page.route('**/api/v2/strategy/status',lambda route:route.fulfill(json={'config':{'date_from':'','date_to':'','enabled':False},'reader':True,'driver':{'available':True}}))
    page.goto(url+'/sources/?tab=strategy');f=page.locator('#st-date-from');f.wait_for();f.fill('01/12/');page.locator('#st-date-to').click();page.wait_for_timeout(16500);assert f.input_value()=='01/12/'
    f.fill('01/12/2026');page.locator('#st-date-to').fill('31/12/2026');page.locator('#st-refresh').click();page.wait_for_timeout(1500);assert f.input_value()=='01/12/2026';assert page.locator('#st-date-to').input_value()=='31/12/2026'
    browser.close();print('PASS browser draft through polling and manual refresh')
