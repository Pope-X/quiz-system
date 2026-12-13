import os
import io
import time
from flask import Flask, render_template, request, jsonify
from flask_socketio import SocketIO
from docx import Document
import eventlet

eventlet.monkey_patch()

app = Flask(__name__)
app.config['SECRET_KEY'] = 'quiz-secret'
socketio = SocketIO(app, cors_allowed_origins='*', async_mode='eventlet')

PLAYER_COUNT = 10
WIN_SCORE = 100
ANSWER_TIME_LIMIT = 5000

state = {
    'question_bank': [],
    'current_index': 0,
    'current_question': None,
    'buzzed_player': None,
    'wrong_this_q': set(),
    'game_winner': None,
    'answer_deadline': None,
    'phase': 'idle',
    'players': []
}

def reset_players():
    state['players'] = [
        {'id': i, 'name': f'选手{i}', 'score': 0, 'buzz_time': None}
        for i in range(1, PLAYER_COUNT + 1)
    ]

reset_players()

def snapshot():
    ranked = sorted(
        state['players'],
        key=lambda p: (-p['score'],
                       p['buzz_time'] if p['buzz_time'] else float('inf'),
                       p['id'])
    )
    return {
        'current_index': state['current_index'],
        'total': len(state['question_bank']),
        'current_question': state['current_question'],
        'buzzed_player': state['buzzed_player'],
        'wrong_this_q': list(state['wrong_this_q']),
        'game_winner': state['game_winner'],
        'answer_deadline': state['answer_deadline'],
        'phase': state['phase'],
        'players': state['players'],
        'ranked': ranked,
    }

def broadcast():
    socketio.emit('state', snapshot())

def parse_docx(file_stream):
    doc = Document(file_stream)
    lines = [p.text.strip() for p in doc.paragraphs if p.text.strip()]

    def is_opt(text, letter):
        for prefix in (f'{letter}.', f'{letter}、', f'{letter}：', f'{letter}:', f'{letter} '):
            if text.startswith(prefix):
                return True
        return False

    def clean(text, letter):
        for prefix in (f'{letter}.', f'{letter}、', f'{letter}：', f'{letter}:', f'{letter} '):
            if text.startswith(prefix):
                return text[len(prefix):].strip()
        return text.strip()

    questions = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if line in ('---', '————', '========', '—'):
            i += 1
            continue
        if i + 5 < n:
            q = line
            o1, o2, o3, o4 = lines[i+1], lines[i+2], lines[i+3], lines[i+4]
            ans_line = lines[i+5]
            if (is_opt(o1, 'A') and is_opt(o2, 'B')
                    and is_opt(o3, 'C') and is_opt(o4, 'D')
                    and ans_line.startswith('答案')):
                ans_text = ans_line.replace('答案', '').strip().strip('：:').strip().upper()
                amap = {'A': 0, 'B': 1, 'C': 2, 'D': 3}
                if ans_text in amap:
                    questions.append({
                        'q': q,
                        'opts': [clean(o1,'A'), clean(o2,'B'), clean(o3,'C'), clean(o4,'D')],
                        'ans': amap[ans_text]
                    })
                    i += 6
                    continue
        i += 1
    return questions

@app.route('/')
def master():
    return render_template('master.html')

@app.route('/player')
def player():
    return render_template('player.html')

@app.route('/upload_word', methods=['POST'])
def upload_word():
    if 'file' not in request.files:
        return jsonify({'ok': False, 'msg': '没有文件'}), 400
    f = request.files['file']
    if not f.filename.endswith('.docx'):
        return jsonify({'ok': False, 'msg': '只支持 .docx 文件'}), 400
    try:
        bank = parse_docx(io.BytesIO(f.read()))
        if not bank:
            return jsonify({'ok': False, 'msg': '未解析到题目，请检查格式'}), 400
        state['question_bank'] = bank
        state['current_index'] = 0
        state['current_question'] = None
        state['buzzed_player'] = None
        state['wrong_this_q'] = set()
        state['game_winner'] = None
        state['answer_deadline'] = None
        state['phase'] = 'idle'
        reset_players()
        broadcast()
        return jsonify({'ok': True, 'count': len(bank)})
    except Exception as e:
        return jsonify({'ok': False, 'msg': f'解析失败: {e}'}), 500

@socketio.on('connect')
def on_connect():
    socketio.emit('state', snapshot(), to=request.sid)

def answer_watcher(pid):
    eventlet.sleep(ANSWER_TIME_LIMIT / 1000.0 + 0.1)
    if state['buzzed_player'] == pid and state['phase'] == 'answering':
        state['wrong_this_q'].add(pid)
        state['buzzed_player'] = None
        state['answer_deadline'] = None
        state['phase'] = 'buzzing' if state['current_question'] else 'idle'
        broadcast()

@socketio.on('buzz')
def on_buzz(data):
    pid = data.get('player_id')
    if pid is None: return
    if state['current_question'] is None: return
    if state['buzzed_player'] is not None: return
    if pid in state['wrong_this_q']: return
    player = next((p for p in state['players'] if p['id'] == pid), None)
    if not player or player['score'] >= WIN_SCORE: return

    player['buzz_time'] = int(time.time() * 1000)
    state['buzzed_player'] = pid
    state['phase'] = 'answering'
    state['answer_deadline'] = player['buzz_time'] + ANSWER_TIME_LIMIT
    broadcast()
    socketio.start_background_task(answer_watcher, pid)

@socketio.on('answer')
def on_answer(data):
    pid = data.get('player_id')
    choice = data.get('choice')
    if state['buzzed_player'] != pid or state['phase'] != 'answering': return
    if state['current_question'] is None: return
    if choice is None or not (0 <= choice <= 3): return
    if state['answer_deadline'] and int(time.time()*1000) > state['answer_deadline']:
        state['wrong_this_q'].add(pid)
        state['buzzed_player'] = None
        state['answer_deadline'] = None
        state['phase'] = 'buzzing'
        broadcast()
        return

    player = next((p for p in state['players'] if p['id'] == pid), None)
    correct = (choice == state['current_question']['ans'])
    if correct:
        player['score'] += 10
        if player['score'] >= WIN_SCORE and state['game_winner'] is None:
            state['game_winner'] = pid
        state['buzzed_player'] = None
        state['answer_deadline'] = None
        state['phase'] = 'question_end'
    else:
        state['wrong_this_q'].add(pid)
        state['buzzed_player'] = None
        state['answer_deadline'] = None
        state['phase'] = 'buzzing'
    broadcast()

@socketio.on('next_question')
def on_next(data):
    if state['current_index'] + 1 >= len(state['question_bank']):
        state['current_question'] = None
        state['phase'] = 'idle'
        broadcast()
        return
    state['current_index'] += 1
    state['current_question'] = state['question_bank'][state['current_index']]
    state['wrong_this_q'] = set()
    state['buzzed_player'] = None
    state['answer_deadline'] = None
    state['phase'] = 'buzzing'
    broadcast()

@socketio.on('skip_question')
def on_skip(data):
    on_next(data)

@socketio.on('start_game')
def on_start(data):
    if not state['question_bank']: return
    state['current_index'] = 0
    state['current_question'] = state['question_bank'][0]
    state['wrong_this_q'] = set()
    state['buzzed_player'] = None
    state['game_winner'] = None
    state['answer_deadline'] = None
    state['phase'] = 'buzzing'
    reset_players()
    broadcast()

@socketio.on('reset_game')
def on_reset(data):
    state['current_index'] = 0
    state['current_question'] = None
    state['wrong_this_q'] = set()
    state['buzzed_player'] = None
    state['game_winner'] = None
    state['answer_deadline'] = None
    state['phase'] = 'idle'
    reset_players()
    broadcast()

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    socketio.run(app, host='0.0.0.0', port=port)