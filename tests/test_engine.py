import tempfile
import unittest
from pathlib import Path
from app.engine import Engine

class EngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.e=Engine(Path(self.tmp.name)/'test.db')
    def tearDown(self): self.tmp.cleanup()
    def test_news_dedup(self):
        for _ in range(2):self.e.news('news-123','안랩 보안 수주','','053800')
        self.assertEqual(len(self.e.snapshot()['news']),1)
    def test_categories_persist(self):
        self.e.assign_categories(['005930'],'반도체')
        self.assertEqual(Engine(self.e.path).categories()['005930'],'반도체')

if __name__=='__main__':unittest.main()
