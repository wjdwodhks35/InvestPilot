import tempfile
import unittest
from pathlib import Path
from fastapi.testclient import TestClient
from app import main
from app.engine import Engine

class ApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.old=main.engine
        main.engine=Engine(Path(self.tmp.name)/'api.db')
        self.client=TestClient(main.app)
    def tearDown(self):
        self.client.close()
        main.engine=self.old
        self.tmp.cleanup()
    def test_home_and_news_state(self):
        self.assertEqual(self.client.get('/').status_code,200)
        main.engine.news('api-news-1','안랩 보안 수주','','053800')
        self.assertEqual([n['id'] for n in self.client.get('/api/state').json()['news']],['api-news-1'])
    def test_removed_paper_and_lab_routes(self):
        for method,path in [('post','/api/quotes'),('post','/api/orders'),('put','/api/rules'),('post','/api/news'),
                            ('put','/api/paper/source'),('post','/api/market/refresh'),('get','/api/market/quotes'),
                            ('get','/lab'),('get','/lab/us'),('get','/lab/comparison'),('get','/api/experiments/status'),
                            ('get','/api/settings/market-data')]:
            self.assertIn(getattr(self.client,method)(path,json={}).status_code if method!='get' else self.client.get(path).status_code,(404,405),path)
