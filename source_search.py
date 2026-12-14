"""Find public Douyin video links for a candidate; a search hit has no SKU or sales attribution."""
from html.parser import HTMLParser
from urllib.parse import urlencode, urlsplit
from urllib.request import Request,urlopen
import re


class VideoLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links={}
        self.current=None
        self.words=[]

    def handle_starttag(self, tag, attrs):
        if tag!='a':return
        attrs=dict(attrs)
        url=urlsplit(attrs.get('data-mdurl') or attrs.get('href') or '')
        match=re.fullmatch(r'/video/([0-9]{15,21})/?',url.path)
        self.current=match[1] if match and url.hostname in ('www.douyin.com','douyin.com') else None
        self.words=[]

    def handle_data(self,text):
        if self.current:self.words.append(text)

    def handle_endtag(self,tag):
        if tag=='a' and self.current:
            title=' '.join(''.join(self.words).split())
            if title and len(title)>len(self.links.get(self.current,'')):
                self.links[self.current]=title[:240]
            self.current=None


def search_videos(name):
    query=name+' 抖音'
    url='https://www.so.com/s?'+urlencode({'q':query})
    req=Request(url,headers={'User-Agent':'Mozilla/5.0','Accept':'text/html'})
    with urlopen(req,timeout=15) as response:
        raw=response.read(3000000).decode('utf-8','replace')
    parser=VideoLinks()
    parser.feed(raw)
    return url,[dict(video_id=k,title=v) for k,v in parser.links.items() if len(v)>6][:20]
