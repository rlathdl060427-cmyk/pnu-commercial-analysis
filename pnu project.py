import os
import re
import glob
import json
import platform
import unicodedata
import urllib.request
import urllib.parse
import urllib.error
import xml.etree.ElementTree as ET
from datetime import datetime

import pandas as pd
import matplotlib.pyplot as plt
import matplotlib.font_manager as fm
import streamlit as st
from kiwipiepy import Kiwi

# ==========================================
# 0. 페이지 설정 및 한글 폰트 자동 설정 (로컬 + 깃허브 배포 호환)
# ==========================================
st.set_page_config(
    page_title="부산대(장전동) 상권 개·폐업 및 대중 인식 비교 분석",
    page_icon="📊",
    layout="wide"
)

def get_korean_font_path():
    # 1순위: 프로젝트 폴더에 직접 넣은 폰트
    local_fonts = ["NanumGothic.ttf", "malgun.ttf", "AppleGothic.ttf"]
    for lf in local_fonts:
        if os.path.exists(lf):
            return lf

    # 2순위: 운영체제(Windows / Mac / Linux) 기본 한글 폰트
    system = platform.system()
    candidates = []
    if system == "Windows":
        candidates = [
            "C:/Windows/Fonts/malgun.ttf",
            "C:/Windows/Fonts/NanumGothic.ttf",
        ]
    elif system == "Darwin":  # macOS
        candidates = [
            "/System/Library/Fonts/Supplemental/AppleGothic.ttf",
            "/Library/Fonts/NanumGothic.ttf",
            "/System/Library/Fonts/AppleSDGothicNeo.ttc",
        ]
    else:  # Linux (Streamlit Cloud)
        candidates = [
            "/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return None

FONT_PATH = get_korean_font_path()
if FONT_PATH:
    font_prop = fm.FontProperties(fname=FONT_PATH)
    plt.rcParams["font.family"] = font_prop.get_name()
plt.rcParams["axes.unicode_minus"] = False


# ==========================================
# 1. 공공데이터(장전동 일반·휴게음식점) 로드 및 정제
# ==========================================
def find_csv_file(keyword):
    """Mac(NFD)/Windows(NFC) 파일명 인코딩 차이를 무시하고 CSV 파일 탐색"""
    for f in glob.glob("*.csv"):
        norm_name = unicodedata.normalize("NFC", f)
        if keyword in norm_name:
            return f
    return None

@st.cache_data
def load_store_data():
    files = {
        "일반음식점": find_csv_file("일반음식점"),
        "휴게음식점": find_csv_file("휴게음식점"),
    }
    dfs = []
    for biz_type, filepath in files.items():
        if filepath is None:
            continue
        df = None
        for enc in ["cp949", "utf-8", "euc-kr"]:
            try:
                df = pd.read_csv(filepath, encoding=enc, low_memory=False)
                break
            except Exception:
                continue
        if df is None:
            continue

        # 장전동 필터링 (지번주소 또는 도로명주소 기준)
        jibun_mask = df["지번주소"].astype(str).str.contains("장전동", na=False) if "지번주소" in df.columns else False
        road_mask = df["도로명주소"].astype(str).str.contains("장전", na=False) if "도로명주소" in df.columns else False
        sub = df[jibun_mask | road_mask].copy()
        sub["구분"] = biz_type

        # [데이터 정제] 피시방, 노래방, 만화방, 편의점 및 비식음료 부대업태 제외
        exclude_keywords = (
            r"PC|피씨|피시|노래|코인|만화|북카페|보드게임|키즈카페|"
            r"편의점|GS25|CU|씨유|세븐일레븐|이마트24|미니스톱|유원지|매점"
        )
        if "사업장명" in sub.columns:
            sub = sub[~sub["사업장명"].astype(str).str.contains(exclude_keywords, case=False, na=False)]

        if biz_type == "휴게음식점":
            exclude_types = ["일반조리판매", "기타", "유원지", "백화점", "극장", "철도역구내", "고속도로", "다방"]
            if "업태구분명" in sub.columns:
                sub = sub[~sub["업태구분명"].isin(exclude_types)]
            if "위생업태명" in sub.columns:
                sub = sub[~sub["위생업태명"].isin(exclude_types)]

        dfs.append(sub)

    if not dfs:
        return pd.DataFrame()

    store_df = pd.concat(dfs, ignore_index=True)

    # 날짜 전처리 (연도 및 연도-분기 추출)
    store_df["인허가일자_dt"] = pd.to_datetime(store_df["인허가일자"], errors="coerce")
    store_df["폐업일자_dt"] = pd.to_datetime(store_df["폐업일자"], errors="coerce")

    store_df["개업연도"] = store_df["인허가일자_dt"].dt.year
    store_df["개업분기"] = store_df["인허가일자_dt"].dt.to_period("Q").astype(str)

    store_df["폐업연도"] = store_df["폐업일자_dt"].dt.year
    store_df["폐업분기"] = store_df["폐업일자_dt"].dt.to_period("Q").astype(str)

    return store_df


# ==========================================
# 2. 네이버 클라우드 검색어 트렌드 API 호출 (Secrets 보안 적용)
# ==========================================
try:
    NCP_CLIENT_ID = st.secrets["NCP_CLIENT_ID"]
    NCP_CLIENT_SECRET = st.secrets["NCP_CLIENT_SECRET"]
except Exception:
    NCP_CLIENT_ID = os.getenv("NCP_CLIENT_ID", "")
    NCP_CLIENT_SECRET = os.getenv("NCP_CLIENT_SECRET", "")

@st.cache_data(ttl=3600)
def fetch_naver_trend(start_year=2016, end_year=2026):
    if not NCP_CLIENT_ID or not NCP_CLIENT_SECRET:
        st.info("ℹ️ 네이버 API 키가 설정되지 않아 검색어 트렌드 그래프는 생략됩니다. (Streamlit Secrets에 키를 등록해 주세요.)")
        return pd.DataFrame()

    url = "https://naverapihub.apigw.ntruss.com/search-trend/v1/search"
    start_date = f"{max(start_year, 2016)}-01-01"
    end_date = f"{min(end_year, datetime.now().year)}-12-31"
    if end_year >= datetime.now().year:
        end_date = datetime.now().strftime("%Y-%m-%d")

    body = {
        "startDate": start_date,
        "endDate": end_date,
        "timeUnit": "month",
        "keywordGroups": [
            {"groupName": "부산대 상권·맛집", "keywords": ["부산대 맛집", "부산대 카페", "부산대 술집", "부산대 상권"]},
            {"groupName": "부산대 공실·폐업", "keywords": ["부산대 공실", "부산대 폐업", "부산대 상권 침체"]},
        ],
    }

    req = urllib.request.Request(url)
    req.add_header("X-NCP-APIGW-API-KEY-ID", NCP_CLIENT_ID)
    req.add_header("X-NCP-APIGW-API-KEY", NCP_CLIENT_SECRET)
    req.add_header("Content-Type", "application/json")

    try:
        response = urllib.request.urlopen(req, data=json.dumps(body).encode("utf-8"), timeout=10)
        res_data = json.loads(response.read().decode("utf-8"))

        records = []
        for group in res_data.get("results", []):
            title = group["title"]
            for item in group["data"]:
                dt = pd.to_datetime(item["period"])
                records.append({
                    "연도": dt.year,
                    "분기": str(dt.to_period("Q")),
                    "키워드그룹": title,
                    "검색지수": item["ratio"],
                })
        df_trend = pd.DataFrame(records)
        if not df_trend.empty:
            pivoted = df_trend.pivot_table(
                index=["연도", "분기"], columns="키워드그룹", values="검색지수", aggfunc="mean"
            ).reset_index()
            return pivoted
    except urllib.error.HTTPError as e:
        err_msg = e.read().decode("utf-8", errors="ignore")
        st.error(f"네이버 API 상세 에러 ({e.code}): {err_msg}")
    except Exception as e:
        st.warning(f"네이버 API 호출 중 안내: {e}")

    return pd.DataFrame()


# ==========================================
# 3. Google 뉴스 RSS 수집 + Kiwi 형태소/감성 분석
# ==========================================
@st.cache_resource
def get_kiwi():
    return Kiwi()

POS_WORDS = {
    "맛집", "핫플", "회복", "활성화", "부활", "인기", "성장", "호황", "유입", "창업",
    "오픈", "신규", "추천", "매출", "상승", "활기", "청년", "문화", "축제", "지원",
    "개선", "성공", "명소", "변신", "재도약", "확대", "기대", "호평", "만족", "쾌적"
}
NEG_WORDS = {
    "폐업", "공실", "침체", "위기", "하락", "감소", "임대", "문의", "텅", "적자",
    "부진", "물가", "임대료", "부담", "이탈", "쇠퇴", "어려움", "한숨", "타격", "불황",
    "휴업", "철수", "썰렁", "급감", "악화", "고물가", "원가", "인상", "폐점", "위축"
}

@st.cache_data(ttl=3600)
def fetch_and_analyze_news():
    queries = [
        "부산대 상권", "부산대 맛집", "부산대 공실", "장전동 상권",
        "부산대 앞", "부산대 폐업", "부산대 대학로", "금정구 상권",
        "장전동 맛집", "부산대 카페"
    ]
    articles = []
    seen_titles = set()

    for q in queries:
        encoded_q = urllib.parse.quote(q)
        rss_url = f"https://news.google.com/rss/search?q={encoded_q}&hl=ko&gl=KR&ceid=KR:ko"
        try:
            req = urllib.request.Request(rss_url, headers={"User-Agent": "Mozilla/5.0"})
            xml_data = urllib.request.urlopen(req, timeout=10).read()
            root = ET.fromstring(xml_data)
            for item in root.findall(".//item"):
                title = item.find("title").text if item.find("title") is not None else ""
                pub_date = item.find("pubDate").text if item.find("pubDate") is not None else ""
                clean_title = re.sub(r"\s*-\s*[^-]+$", "", title).strip()
                if not clean_title or clean_title in seen_titles:
                    continue
                seen_titles.add(clean_title)

                dt = pd.to_datetime(pub_date, errors="coerce")
                year = dt.year if pd.notnull(dt) else datetime.now().year
                quarter = str(dt.to_period("Q")) if pd.notnull(dt) else f"{year}Q1"
                articles.append({
                    "검색어": q,
                    "제목": clean_title,
                    "연도": int(year),
                    "분기": quarter,
                    "발행일": dt.strftime("%Y-%m-%d") if pd.notnull(dt) else "",
                })
        except Exception:
            continue

    df_news = pd.DataFrame(articles)
    if df_news.empty:
        return df_news

    kiwi = get_kiwi()
    stopwords = {"부산대", "부산", "상권", "장전동", "금정구", "대학가", "뉴스", "기자", "오늘", "최근", "지역", "곳", "등", "수", "것"}

    pos_counts, neg_counts, scores, tokens_display, all_tokens_per_row = [], [], [], [], []

    for title in df_news["제목"]:
        tokens = kiwi.tokenize(title)
        nouns_verbs = [
            t.form for t in tokens
            if t.tag.startswith(("NNG", "NNP", "VA", "VV")) and len(t.form) > 1 and t.form not in stopwords
        ]
        p_cnt = sum(1 for w in nouns_verbs if w in POS_WORDS)
        n_cnt = sum(1 for w in nouns_verbs if w in NEG_WORDS)
        if p_cnt + n_cnt > 0:
            score = round(((p_cnt - n_cnt) / (p_cnt + n_cnt)) * 50 + 50, 1)
        else:
            score = 50.0

        pos_counts.append(p_cnt)
        neg_counts.append(n_cnt)
        scores.append(score)
        tokens_display.append(", ".join(nouns_verbs[:8]))
        all_tokens_per_row.append(nouns_verbs)

    df_news["긍정키워드수"] = pos_counts
    df_news["부정키워드수"] = neg_counts
    df_news["감성점수"] = scores
    df_news["추출키워드"] = tokens_display
    df_news["전체토큰"] = all_tokens_per_row

    return df_news


# ==========================================
# 4. 메인 대시보드 UI 구성
# ==========================================
st.title("📊 부산대(장전동) 상권 개·폐업 추이와 대중 인식 비교 분석")
st.markdown(
    "**핵심 질문:** *부산대 상권의 실제 개·폐업 통계 변화와 네이버 검색 트렌드 및 뉴스 속 대중의 인식(긍·부정 감성 및 키워드) 변화는 일치하는가?*"
)
st.caption("※ 데이터 정제 기준: 금정구 장전동 소재 일반음식점 및 순수 식음료 휴게음식점 대상 (PC방, 노래방, 만화방, 편의점 등 부대시설 제외)")

store_df = load_store_data()
if store_df.empty:
    st.error("CSV 파일을 찾을 수 없습니다. `식품_일반음식점_부산금정구.csv`와 `식품_휴게음식점_부산금정구.csv`를 코드와 같은 폴더에 넣어주세요.")
    st.stop()

# --- 사이드바 필터 ---
st.sidebar.header("🔍 분석 조건 필터")
biz_options = ["전체", "일반음식점", "휴게음식점"]
selected_biz = st.sidebar.selectbox("업종 구분", biz_options)

year_range = st.sidebar.slider("분석 연도 범위", min_value=2015, max_value=2026, value=(2017, 2025))
time_unit = st.sidebar.radio("집계 기준 단위", ["연도별", "분기별"], horizontal=True)

# 업종 필터링
filtered_store = store_df.copy()
if selected_biz != "전체":
    filtered_store = filtered_store[filtered_store["구분"] == selected_biz]

# 개·폐업 집계
if time_unit == "연도별":
    open_grp = filtered_store[
        filtered_store["개업연도"].between(year_range[0], year_range[1])
    ].groupby("개업연도").size().reset_index(name="개업수").rename(columns={"개업연도": "시기"})

    close_grp = filtered_store[
        filtered_store["폐업연도"].between(year_range[0], year_range[1])
    ].groupby("폐업연도").size().reset_index(name="폐업수").rename(columns={"폐업연도": "시기"})

    merged_store = pd.merge(open_grp, close_grp, on="시기", how="outer").fillna(0).sort_values("시기")
    merged_store["시기"] = merged_store["시기"].astype(int).astype(str)
else:
    open_grp = filtered_store[
        filtered_store["개업연도"].between(year_range[0], year_range[1])
    ].groupby("개업분기").size().reset_index(name="개업수").rename(columns={"개업분기": "시기"})

    close_grp = filtered_store[
        filtered_store["폐업연도"].between(year_range[0], year_range[1])
    ].groupby("폐업분기").size().reset_index(name="폐업수").rename(columns={"폐업분기": "시기"})

    merged_store = pd.merge(open_grp, close_grp, on="시기", how="outer").fillna(0).sort_values("시기")

merged_store["개업수"] = merged_store["개업수"].astype(int)
merged_store["폐업수"] = merged_store["폐업수"].astype(int)
merged_store["순증감(개업-폐업)"] = merged_store["개업수"] - merged_store["폐업수"]

# 네이버 트렌드 데이터 조인 (Join)
trend_df = fetch_naver_trend(year_range[0], year_range[1])
if not trend_df.empty:
    if time_unit == "연도별":
        trend_agg = trend_df.groupby("연도").mean(numeric_only=True).reset_index()
        trend_agg["시기"] = trend_agg["연도"].astype(str)
    else:
        trend_agg = trend_df.groupby("분기").mean(numeric_only=True).reset_index()
        trend_agg["시기"] = trend_agg["분기"].astype(str)
    final_df = pd.merge(merged_store, trend_agg, on="시기", how="left")
else:
    final_df = merged_store.copy()

# 뉴스 데이터 수집 및 연도 필터링 + 조인
news_df = fetch_and_analyze_news()
if not news_df.empty:
    filtered_news = news_df[news_df["연도"].between(year_range[0], year_range[1])].copy()
    filtered_nouns = [tok for toks in filtered_news["전체토큰"] for tok in toks]
    word_freq = pd.Series(filtered_nouns).value_counts().to_dict() if filtered_nouns else {}

    if not filtered_news.empty:
        news_col = "연도" if time_unit == "연도별" else "분기"
        news_agg = filtered_news.groupby(news_col).agg(
            뉴스건수=("제목", "count"),
            평균감성점수=("감성점수", "mean")
        ).reset_index()
        news_agg["시기"] = news_agg[news_col].astype(str)
        final_df = pd.merge(final_df, news_agg[["시기", "뉴스건수", "평균감성점수"]], on="시기", how="left")
else:
    filtered_news = pd.DataFrame()
    word_freq = {}

# --- 상단 KPI 카드 ---
col1, col2, col3, col4 = st.columns(4)
total_open = int(final_df["개업수"].sum())
total_close = int(final_df["폐업수"].sum())
net_diff = total_open - total_close
avg_sent = round(filtered_news["감성점수"].mean(), 1) if not filtered_news.empty else 50.0

col1.metric("선택 기간 총 개업 수", f"{total_open:,} 개소")
col2.metric("선택 기간 총 폐업 수", f"{total_close:,} 개소")
col3.metric("상권 순증감 (개업-폐업)", f"{net_diff:+,} 개소", delta=f"{net_diff:+,}")
col4.metric(
    "뉴스 평균 긍정 감성지수",
    f"{avg_sent} / 100점" if not filtered_news.empty else "데이터 없음",
    help="50점 기준: 높을수록 긍정(회복·맛집), 낮을수록 부정(공실·침체)"
)

st.divider()

# --- 탭 메뉴 구성 ---
tab1, tab2, tab3 = st.tabs([
    "📈 1. 개·폐업 추이 vs 검색 트렌드 비교",
    "💬 2. 뉴스 감성 분석 & 핵심 키워드 TOP 15",
    "📋 3. 병합(Join) 데이터셋 및 원문 확인"
])

# [탭 1] 개·폐업 vs 검색 트렌드 이중축 그래프
with tab1:
    st.subheader(f"장전동({selected_biz}) 실제 개·폐업 수 vs 네이버 검색 관심도 추이 ({time_unit})")

    fig, ax1 = plt.subplots(figsize=(12, 5))
    x = range(len(final_df))
    width = 0.36

    ax1.bar([i - width/2 for i in x], final_df["개업수"], width=width, label="신규 개업 수(개소)", color="#2E86C1", alpha=0.85)
    ax1.bar([i + width/2 for i in x], final_df["폐업수"], width=width, label="폐업 수(개소)", color="#E74C3C", alpha=0.85)

    ax1.set_ylabel("인허가 및 폐업 점포 수 (개소)", fontsize=11)
    ax1.set_xticks(list(x))
    ax1.set_xticklabels(final_df["시기"], rotation=45 if time_unit == "분기별" else 0)
    ax1.grid(axis="y", linestyle="--", alpha=0.4)

    # 오른쪽 축: 네이버 검색어 트렌드
    ax2 = ax1.twinx()
    if "부산대 상권·맛집" in final_df.columns:
        ax2.plot(x, final_df["부산대 상권·맛집"], color="#27AE60", marker="o", linewidth=2.5, label="네이버 검색지수 (맛집·상권)")
    if "부산대 공실·폐업" in final_df.columns:
        ax2.plot(x, final_df["부산대 공실·폐업"], color="#8E44AD", marker="s", linestyle="--", linewidth=2, label="네이버 검색지수 (공실·폐업)")
    ax2.set_ylabel("네이버 검색어 트렌드 지수 (상대값 0~100)", fontsize=11)
    ax2.set_ylim(0, 100)

    # 범례 통합
    handles1, labels1 = ax1.get_legend_handles_labels()
    handles2, labels2 = ax2.get_legend_handles_labels()
    ax1.legend(handles1 + handles2, labels1 + labels2, loc="upper left", frameon=True)

    plt.title("부산대 상권 실제 개·폐업 통계와 대중 검색 관심도 비교", fontsize=13, pad=12)
    plt.tight_layout()
    st.pyplot(fig)

    st.info(
        "💡 **해석 가이드:** 막대그래프(파랑=개업, 빨강=폐업)의 교차 시점과 꺾은선그래프(초록='부산대 맛집·상권' 검색량, 보라='공실·폐업' 검색량)의 증감을 비교하면, "
        "실제 점포 폐업이 급증하던 시기와 대중의 '상권 침체/공실' 인식 확산 시점 간의 시차(Time-lag)와 회복 추세를 확인할 수 있습니다."
    )

# [탭 2] Kiwi 형태소 분석 기반 감성 분포 & 핵심 키워드 TOP 15 차트
with tab2:
    st.caption(f"※ 현재 선택된 분석 기간: **{year_range[0]}년 ~ {year_range[1]}년** (해당 기간에 발행된 뉴스 {len(filtered_news):,}건 기준)")

    # 관련 없는 키워드 실시간 제외 기능
    default_exclude = "영수, 영숙, 교수, 대학, 개최, 자율, 살리, 현커, 탄생, 커플"
    exclude_input = st.text_input(
        "🚫 차트에서 제외할 키워드 입력 (쉼표로 구분하여 추가하면 즉시 반영됩니다)",
        value=default_exclude
    )
    user_stopwords = {w.strip() for w in exclude_input.split(",") if w.strip()}

    filtered_word_freq = {
        w: c for w, c in word_freq.items() if w not in user_stopwords
    }

    if filtered_news.empty:
        st.info(
            f"선택하신 **{year_range[0]}년 ~ {year_range[1]}년** 기간에 수집된 뉴스 기사가 없습니다. "
            "Google 뉴스 RSS는 최신 기사 위주로 제공되므로, 왼쪽 사이드바의 분석 연도 범위를 최근 연도까지 넓혀 주세요."
        )
    else:
        c1, c2 = st.columns([1.1, 1])

        with c1:
            st.subheader("☁️ '부산대 상권·맛집' 뉴스 핵심 키워드 TOP 15")
            if filtered_word_freq:
                top_items = list(filtered_word_freq.items())[:15]
                words = [w for w, c in top_items][::-1]
                counts = [c for w, c in top_items][::-1]

                fig_wc, ax_wc = plt.subplots(figsize=(7, 5))
                bars = ax_wc.barh(words, counts, color="#2E86C1", alpha=0.85)
                ax_wc.set_xlabel("출현 빈도 (회)")
                ax_wc.set_title(f"뉴스 핵심 키워드 출현 빈도 TOP 15 ({year_range[0]}~{year_range[1]})")
                ax_wc.grid(axis="x", linestyle="--", alpha=0.4)
                for bar, cnt in zip(bars, counts):
                    ax_wc.text(bar.get_width() + 0.2, bar.get_y() + bar.get_height()/2, f"{cnt}", va="center")
                plt.tight_layout()
                st.pyplot(fig_wc)
            else:
                st.warning("제외 키워드 적용 후 표시할 단어가 부족합니다.")

        with c2:
            st.subheader("🧭 Kiwi 형태소 기반 뉴스 긍·부정 감성 분포")
            filtered_news["감성구분"] = filtered_news["감성점수"].apply(
                lambda s: "긍정(회복·활성화)" if s > 50 else ("부정(침체·공실)" if s < 50 else "중립")
            )
            sent_counts = filtered_news["감성구분"].value_counts()

            fig_pie, ax_pie = plt.subplots(figsize=(6, 4.5))
            colors = {"긍정(회복·활성화)": "#2ECC71", "중립": "#95A5A6", "부정(침체·공실)": "#E74C3C"}
            ax_pie.pie(
                sent_counts.values,
                labels=sent_counts.index,
                autopct="%1.1f%%",
                startangle=140,
                colors=[colors.get(k, "#3498DB") for k in sent_counts.index]
            )
            ax_pie.set_title(f"수집 뉴스 총 {len(filtered_news)}건 감성 비율 ({year_range[0]}~{year_range[1]})")
            st.pyplot(fig_pie)

            top_keywords = pd.DataFrame(list(filtered_word_freq.items())[:10], columns=["핵심 키워드", "출현 빈도"])
            st.markdown("**상위 출현 핵심 명사/형용사 TOP 10**")
            st.dataframe(top_keywords, use_container_width=True, hide_index=True)

# [탭 3] 병합 데이터셋 및 원문 확인
with tab3:
    st.subheader("🔗 시기별 개·폐업 + 검색 트렌드 + 감성점수 통합(Join) 테이블")
    st.dataframe(final_df, use_container_width=True, hide_index=True)

    csv_export = final_df.to_csv(index=False).encode("utf-8-sig")
    st.download_button(
        label="📥 통합 분석 결과 CSV 다운로드",
        data=csv_export,
        file_name="pnu_commercial_analysis_merged.csv",
        mime="text/csv"
    )

    st.subheader(f"📰 수집된 뉴스 원문 및 Kiwi 감성 점수 상세 ({year_range[0]}~{year_range[1]})")
    if not filtered_news.empty:
        st.dataframe(
            filtered_news[["발행일", "검색어", "제목", "감성점수", "추출키워드"]],
            use_container_width=True,
            hide_index=True
        )
    else:
        st.info("선택된 기간에 해당하는 뉴스 원문이 없습니다.")
