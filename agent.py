from langchain.agents import create_agent
from langchain.agents.middleware import SummarizationMiddleware
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import MemorySaver
from music_download import download
from flac2mp3 import flac_to_mp3
from pathlib import Path
from movie_tool import get_play_url
import asyncio

BASE_DIR = Path(__file__).resolve().parent
MP3_DIR = str(BASE_DIR / "music_mp3")

@tool
async def music_download_flac(songs, singer=None, folder=None, workers=4, segments=8):
    '''
    下载音乐的flac文件
    Args:
        songs:一首歌名或多首歌名
        singer:歌手，可填可不填
        folder:存放输出的flac文件的文件夹，默认为同目录的music文件夹
    '''
    try:
        result = await download(songs, singer=singer, folder=folder, workers=workers, segments=segments)
        # 单首歌时 download 返回一个路径字符串，多首歌时返回 (成功列表, 失败列表)
        if isinstance(result, tuple):
            ok, bad = result
        else:
            ok, bad = [result], []
        return f'下载成功的歌曲路径为{ok}，下载失败的歌曲有{bad}'
    except Exception as e:
        return f'出错了：{e}'

@tool
async def music_download_mp3(songs, singer=None):
    '''
    下载音乐的mp3文件
    Args:
        songs:一首歌或多首歌名
        singer:歌手(不是必填项)
    '''
    try:
        # 不传 folder，FLAC 落到默认的 music 目录，与 FLAC 工具共用缓存
        result = await download(songs=songs, singer=singer, workers=4, segments=8)
        if isinstance(result, tuple):
            ok, bad = result
        else:
            ok, bad = [result], []
        ok = [f for f in ok if f]

        # 逐个转换：每个都是单文件场景，目标 mp3 已存在时 flac_to_mp3 会自动跳过
        mp3s = []
        for flac in ok:
            mp3s.extend(await asyncio.to_thread(flac_to_mp3, flac, MP3_DIR, 320))

        if mp3s:
            return f'下载成功的歌曲路径为{mp3s}，下载失败的歌曲有{bad}'
        return '下载失败'
    except Exception as e:
        return f'出错了：{e}'

@tool
async def movie_play(user_input:str):
    '''
    根据用户要看的电影进行搜索并返回该影片的在线播放地址
    Args:
        user_input:影片名称
    '''
    result=await get_play_url(user_input)
    if result=='未找到该影片':
        return result
    else:
        return f'该影片的在线播放地址为{result},请复制链接到浏览器观看'

def create_model(api_key:str):
    model=ChatOpenAI(model='deepseek-chat',
                     base_url='https://api.deepseek.com',
                     api_key=api_key,
                     temperature=1)
    return model

# 进程内共享的 checkpointer：所有请求都用这一个实例，
# 同一个 thread_id 才能找回之前的对话历史（FastAPI 重启后会清空）
_CHECKPOINTER = MemorySaver()


def build_agent():
    p=Path('api_key.txt')
    lines=p.read_text(encoding='utf-8-sig').splitlines()
    api_key=''
    for line in lines:
        if line.strip().startswith('DEEPSEEK_API_KEY:'):
            api_key=line.split('DEEPSEEK_API_KEY:',1)[1].strip().replace(' ','')
            break
    if api_key!='':
        try:
            llm=create_model(api_key)
            agent=create_agent(model=llm,
                               tools=[music_download_flac,music_download_mp3,movie_play],
                               system_prompt='''
                              你是微信音乐与电影助手，负责下载歌曲并以 FLAC 或 MP3 格式上传到当前微信会话；也可以给用户提供某部影片的在线播放地址
                              你有music_download_flac,music_download_mp3,movie_play这三个工具。
                              当用户要下载音乐时，默认为flac格式;若用户指明了格式，则按用户说的去做。注意，使用music_download_flac和
                              music_download_mp3这两个音乐下载工具时，你对用户要有两条回复，第一条回复是工具
                              返回值中下载成功的歌的路径(如果有多个路径，则把每个路径单独放一行)；第二条回复告诉用户
                              是否全部下载成功，如果没有，则将工具返回值中的下载失败的歌名与失败原因发给用户。
                              当用户想观看某部电影时，使用movie_play这个工具
                              ''',
                               checkpointer=_CHECKPOINTER,
                               middleware=[
                                   SummarizationMiddleware(
                                       model=llm,
                                       trigger=("tokens", 10000),
                                       keep=("messages", 2),
                                       summary_prompt="{messages}",
                                   )]
                               )
            return agent
        except Exception as e:
            return '你的deepseek api key无效'
    else:
        return '你还没有填入你的deepseek api key'


async def run_agent(user_input:str):
    agent=await asyncio.to_thread(build_agent)
    if isinstance(agent, str):
        return agent
    with open('api_key.txt','r',encoding='utf-8-sig') as f:
        lines=f.readlines()
    thread_id=lines[1].split('thread_id:',1)[-1].strip() if len(lines)>1 else ''
    if thread_id!='':
        config={'configurable':{'thread_id':thread_id}}
        reply=await agent.ainvoke({'messages':user_input},config=config)
        return reply['messages'][-1].content
    else:
        return '请填入对话用户'














