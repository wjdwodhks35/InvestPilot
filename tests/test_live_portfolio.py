from app.portfolio import breakdown


def test_categories_currency_separation_and_unknown():
    h={'items':[{'symbol':'005930','quantity':'1','lastPrice':'100','currency':'KRW'},
                {'symbol':'UNKNOWN','quantity':'3','lastPrice':'100','currency':'KRW'},
                {'symbol':'AAPL','quantity':'2','lastPrice':'100','currency':'USD'}]}
    b=breakdown(h,{'AAPL':'기술'})
    kr,us=b['currencies']
    assert kr['currency']=='KRW' and kr['categories'][0]['category']=='미분류'
    assert kr['categories'][0]['weight_pct']==75
    assert us['categories'][0]['weight_pct']==100
    assert not breakdown(None,{})['loaded']
