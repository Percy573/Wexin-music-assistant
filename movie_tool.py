import requests
import json
import re
import asyncio

def get_one_play_url(user_input,base_url):
    user_input=user_input.strip().replace(' ','').replace('之','：')
    headers={"User-Agent": "Mozilla/5.0"}
    params={'wd':user_input,'ac':'detail'}
    resp=requests.get(base_url,
                  headers=headers,
                  params=params)
    resp_dict=json.loads(resp.text)
    vod_name=params['wd']
    play_url=''
    for d in resp_dict['list']:
        if d['vod_name']==vod_name:
            play_url=d['vod_play_url']
            break
    if play_url!='':
        clear_play_url=re.findall(r'正片[$]https://[^\s$]+?index.m3u8',play_url)[0].replace('正片$','')
        return clear_play_url
    else:
        return ''

async def get_play_url(user_input):
    result=[await asyncio.to_thread(get_one_play_url,
                                    user_input,
                                    'https://www.hongniuzy2.com/api.php/provide/vod'
                                    ),
            await asyncio.to_thread(get_one_play_url,
                                    user_input,
                                    'https://api.guangsuapi.com/api.php/provide/vod'
                                    )
            ]
    for final_url in result:
        if final_url!='':
            return final_url
    return '未找到该影片'

