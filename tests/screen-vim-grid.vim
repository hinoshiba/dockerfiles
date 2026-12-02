" Run by tests/screen-vim-grid.sh. The nested Vim records the cells it intends
" to display. The outer Vim uses libvterm to render the actual PTY output.
if $VIM_GRID_CHILD ==# 'cursor'
  function! s:PublishCursor(timer)
    if !filereadable($HOME . '/cursor-request') | return | endif
    let request = get(readfile($HOME . '/cursor-request'), 0, '')
    let id = win_getid()
    let state = {'request': request, 'mode': mode(), 'line': getline('.'), 'byte': col('.'),
          \ 'position': screenpos(id, line('.'), col('.')), 'anchor': screenpos(id, 1, 1)}
    if state !=# get(s:, 'previous', {})
      call writefile([json_encode(state)], $HOME . '/cursor.tmp')
      call rename($HOME . '/cursor.tmp', $HOME . '/cursor')
      let s:previous = state
    endif
  endfunction
  let g:NERDTreeWinSize = 12
  execute 'NERDTree' fnameescape($HOME . '/tree')
  wincmd p
  call setline(1, ['GRIDORIGIN', 'ASCII before 日本語 right|tail'])
  call cursor(2, stridx(getline(2), '|') + 1)
  " A timer can inspect Insert mode without sending a mapping or forcing redraw.
  autocmd VimEnter * call timer_start(30, function('s:PublishCursor'), {'repeat': -1})
  finish
endif

if !empty($VIM_GRID_CHILD)
  if $VIM_GRID_CHILD !=# 'titles'
    execute 'NERDTree' fnameescape($HOME . '/tree')
  endif
  function! CaptureCells(timer)
    let rows = []
    for row in range(1, &lines)
      let cells = {}
      for column in range(1, &columns)
        let value = screenstring(row, column)
        if value !=# ' ' && !empty(value)
          let cells[column] = value
        endif
      endfor
      call add(rows, cells)
    endfor
    call writefile([json_encode({'rows': rows, 'columns': &columns, 'term': &term,
          \ 'filename': expand('%:t'), 'panes': winnr('$'), 'tree': &filetype, 'expanded': search('子ども.txt', 'nw')})], $HOME . '/expected.tmp')
    call rename($HOME . '/expected.tmp', $HOME . '/expected')
  endfunction
  autocmd VimEnter * call timer_start(200, function('CaptureCells'))
  nnoremap <silent> Q :call timer_start(30, function('CaptureCells'))<CR>
  finish
endif

set encoding=utf-8 columns=120 lines=45
let s:report = $HOME . '/report'
call writefile([], s:report)

function! ActualCells(buffer, row, width)
  let cells = {}
  let column = 1
  for cell in term_scrape(a:buffer, a:row)
    if column > a:width | break | endif
    if !empty(cell.chars) && cell.chars !=# ' '
      let cells[column] = cell.chars
    endif
    let column += cell.width
  endfor
  return cells
endfunction

function! SendKeys(buffer, split, keys)
  if a:split
    call system('screen -S vim-grid -p 0 -X stuff ' . shellescape(a:keys))
    if v:shell_error | throw 'could not send input to Screen window 0' | endif
  else
    call term_sendkeys(a:buffer, a:keys)
  endif
endfunction

function! ExpectedGrid(buffer, label, initial, split)
  let file = $HOME . '/expected'
  if !a:initial
    call delete(file)
    call SendKeys(a:buffer, a:split, 'Q')
  endif
  for unused in range(100)
    call term_wait(a:buffer, 30)
    if filereadable(file) | break | endif
  endfor
  if !filereadable(file) | throw a:label . ': inner Vim did not answer' | endif
  let expected = json_decode(readfile(file)[0])
  call delete(file)
  return expected
endfunction

function! CompareGrid(buffer, label, expected)
  let mismatches = 0
  for row in range(1, len(a:expected.rows))
    let observed = ActualCells(a:buffer, row, a:expected.columns)
    call assert_equal(-1, stridx(term_getline(a:buffer, row), '^[k['), a:label . ' raw title')
    if observed !=# a:expected.rows[row - 1]
      let mismatches += 1
      if mismatches == 1
        call add(v:errors, printf('%s row %d differs: %s', a:label, row, term_getline(a:buffer, row)))
      endif
    endif
  endfor
  call writefile([printf('%s: %d rows, %d differing', a:label, len(a:expected.rows), mismatches)], s:report, 'a')
endfunction

function! CheckGrid(buffer, label, term, columns, expanded, initial, split)
  let expected = ExpectedGrid(a:buffer, a:label, a:initial, a:split)
  if a:split
    call assert_inrange(1, a:columns-1, expected.columns, a:label)
  else
    call assert_equal(a:columns, expected.columns, a:label)
  endif
  call assert_equal('nerdtree', expected.tree, a:label)
  call assert_equal(a:term, expected.term, a:label)
  call assert_equal(a:expanded, expected.expanded > 0, a:label)
  if a:term ==# 'screen-256color'
    call assert_match('\[NERD_tree_tab_[0-9]\+\]', term_getline(a:buffer, len(expected.rows)+1), a:label . ' title')
  endif
  call CompareGrid(a:buffer, a:label, expected)
endfunction

function! WaitTitle(buffer, title, ready)
  for unused in range(100)
    call term_wait(a:buffer, 30)
    let height = term_getsize(a:buffer)[0]
    let observed = [trim(term_getline(a:buffer, height-1)), trim(term_getline(a:buffer, height))]
    if filereadable($HOME . a:ready) && observed ==# ['CAP<' . a:title . '>|', 'HST<' . a:title . '>|']
      return
    endif
  endfor
  throw printf('Screen title: expected %s, got %s', string(a:title), string(observed))
endfunction

function! CheckJapaneseFile(buffer, filename, widths)
  for width in a:widths
    call term_setsize(a:buffer, 12, width)
    call term_wait(a:buffer, 200)
    call term_sendkeys(a:buffer, "\<C-a>l")
    call term_wait(a:buffer, 200)
    call delete($HOME . '/title-redrawn')
    call term_sendkeys(a:buffer, ":redraw! | call writefile(['ready'], $HOME . '/title-redrawn')\<CR>")
    call WaitTitle(a:buffer, 'vim', '/title-redrawn')
    let label = printf('%s at %d columns', a:filename, width)
    let expected = ExpectedGrid(a:buffer, label, 0, 0)
    call assert_equal(a:filename, expected.filename, label)
    call assert_equal(2, expected.panes, label)
    call assert_equal(width, expected.columns, label)
    call CompareGrid(a:buffer, label, expected)
    if width >= 80
      call assert_true(stridx(term_getline(a:buffer, len(expected.rows)-1), a:filename) >= 0, label . ' status line')
      call assert_match('本文 BODY', term_getline(a:buffer, 1), label . ' body')
    endif
  endfor
endfunction

function! ExerciseTitles()
  let vimrc = empty($VIM_GRID_VIMRC) ? '/etc/dotfiles/vimrc' : $VIM_GRID_VIMRC
  let screenrc = $HOME . '/title-screenrc'
  call writefile(['startup_message off', 'term screen-256color', 'defutf8 on', 'defencoding utf8',
        \ 'encoding utf8 utf8', 'caption always "CAP<%t>|"', 'hardstatus alwayslastline "HST<%t>|"'], screenrc)
  " Distinguish Vim's first title from Screen's initial window name.
  let command = ['env', 'TERM=xterm-256color', 'VIM_GRID_CHILD=titles', 'screen', '-U', '-S', 'vim-title', '-c', screenrc,
        \ '-t', 'starting', $VIM_GRID_REAL_VIM, '-Nu', vimrc, '-n', '-i', 'NONE', '-S', $VIM_GRID_SCRIPT,
        \ '-c', 'autocmd VimEnter * call writefile(["ready"], $HOME . "/title-ready")']
  let buffer = term_start(command, {'hidden': 1, 'term_rows': 12, 'term_cols': 70})
  try
    call WaitTitle(buffer, 'vim', '/title-ready')
    call term_sendkeys(buffer, ":execute 'file ' . fnameescape(\"親/note\\t\\e.txt\")\<CR>")
    call WaitTitle(buffer, '[note^I^[.txt]', '/title-ready')
    call term_sendkeys(buffer, ":redraw! | call writefile(['ready'], $HOME . '/title-redrawn')\<CR>")
    call WaitTitle(buffer, '[note^I^[.txt]', '/title-redrawn')
    call term_sendkeys(buffer, ":enew!\<CR>")
    call WaitTitle(buffer, 'vim', '/title-ready')
    call mkdir($HOME . '/title-tree')
    let long_name = repeat('資', 22) . '.txt'
    for filename in ['資料.txt', long_name]
      call writefile(['本文 BODY'], $HOME . '/title-tree/' . filename)
    endfor
    call term_sendkeys(buffer, ":edit ~/title-tree/資料.txt | NERDTree ~/title-tree | wincmd p\<CR>")
    call term_wait(buffer, 200)
    call CheckJapaneseFile(buffer, '資料.txt', [125, 80, 40, 100])
    call term_sendkeys(buffer, ':edit ' . fnameescape($HOME . '/title-tree/' . long_name) . "\<CR>")
    call term_wait(buffer, 200)
    call CheckJapaneseFile(buffer, long_name, [40, 125])
    call writefile(['Screen window titles checked after VimEnter and redraw'], s:report, 'a')
  finally
    call system('screen -S vim-title -X quit')
    call term_wait(buffer, 100)
  endtry
endfunction

function! Exercise(mode, outer)
  let vimrc = empty($VIM_GRID_VIMRC) ? '/etc/dotfiles/vimrc' : $VIM_GRID_VIMRC
  let split = a:mode ==# 'layout'
  let argv = [$VIM_GRID_REAL_VIM, '-Nu', vimrc, '-N', '-n', '-i', 'NONE', $HOME . '/tree/editor.txt', '-S', $VIM_GRID_SCRIPT]
  if a:mode !=# 'ordinary'
    let layout = split ? readfile('/etc/dotfiles/screen_layout') : []
    call writefile(layout, $HOME . '/.screen_layout')
    let screenrc = empty($VIM_GRID_SCREENRC) ? '/etc/dotfiles/screenrc' : $VIM_GRID_SCREENRC
    let screen = ['screen', '-U', '-S', 'vim-grid', '-c', screenrc]
    let argv = split ? ['env', 'PATH=' . $VIM_GRID_BIN . ':' . $PATH] + screen : screen + argv
  endif
  let argv = ['env', 'TERM=' . a:outer, 'TERM_PROGRAM=iTerm.app', 'VIM_GRID_CHILD=1'] + argv
  let buffer = term_start(argv, {'hidden': 1, 'term_rows': 28, 'term_cols': 91})
  let label = a:mode . '/' . a:outer
  let inner = a:mode ==# 'ordinary' ? a:outer : 'screen-256color'
  try
    call term_wait(buffer, 750)
    call CheckGrid(buffer, label . ' open', inner, 91, 0, 1, split)
    call SendKeys(buffer, split, "/aaa-親-dir\<CR>\<CR>")
    call term_wait(buffer, 150)
    call CheckGrid(buffer, label . ' expanded', inner, 91, 1, 0, split)
    for [height, width] in [[22, 69], [30, 100]]
      call term_setsize(buffer, height, width)
      call term_wait(buffer, 150)
      call CheckGrid(buffer, label . ' resize', inner, width, 1, 0, split)
    endfor
    call SendKeys(buffer, split, ":redraw!\<CR>")
    call term_wait(buffer, 100)
    call CheckGrid(buffer, label . ' redraw', inner, 100, 1, 0, split)
  finally
    if a:mode !=# 'ordinary'
      call system('screen -S vim-grid -X quit')
    else
      call term_sendkeys(buffer, ":qa!\<CR>")
    endif
    call term_wait(buffer, 100)
  endtry
endfunction

function! AwaitCursor(buffer, label, mode, line, at)
  let file = $HOME . '/cursor'
  call writefile([a:label], $HOME . '/cursor-request')
  let state = {}
  let byte = stridx(a:line, a:at) + 1
  for unused in range(120)
    call term_wait(a:buffer, 25)
    if filereadable(file)
      let state = json_decode(readfile(file)[0])
      if state.request ==# a:label && state.mode ==# a:mode && state.line ==# a:line && state.byte == byte
        return state
      endif
    endif
  endfor
  throw printf('%s: unexpected editor state %s', a:label, state)
endfunction

function! CheckCursor(buffer, split, label, mode, line, at)
  let label = a:split . ' ' . a:label
  let state = AwaitCursor(a:buffer, label, a:mode, a:line, a:at)
  " Find the pane from rendered text, independently of either cursor position.
  for row in range(1, term_getsize(a:buffer)[0])
    let text = term_getline(a:buffer, row)
    let start = stridx(text, 'GRIDORIGIN')
    if start >= 0
      let dy = row - state.anchor.row
      let dx = strdisplaywidth(strpart(text, 0, start)) + 1 - state.anchor.col
      let expected = [dy + state.position.row, dx + state.position.curscol]
      let actual = term_getcursor(a:buffer)
      call assert_equal(a:split ==# 'bottom', dy > 0, label . ' row offset')
      call assert_equal(a:split ==# 'right', dx > 0, label . ' column offset')
      call assert_equal(expected, actual[:1], label . ' cursor')
      call assert_equal(1, actual[2].visible, label . ' visible')
      call writefile([printf('%s: cursor %s, expected %s', label, actual[:1], expected)], s:report, 'a')
      return
    endif
  endfor
  throw a:split . ': editor anchor missing'
endfunction

function! AwaitOutput(buffer, marker)
  for unused in range(120)
    call term_wait(a:buffer, 25)
    for row in range(1, term_getsize(a:buffer)[0])
      if stridx(term_getline(a:buffer, row), a:marker) >= 0 | return | endif
    endfor
  endfor
  throw 'Missing terminal output: ' . a:marker
endfunction

function! ExerciseCursor(split)
  let split = a:split ==# 'right' ? 'split -v' : 'split'
  let peer = $HOME . '/peer-output'
  call writefile([], peer)
  call writefile(['screen -t peer 0 tail -s 0.1 -f "' . peer . '"', split, 'focus', 'screen -t editor 1 vim'],
        \ $HOME . '/.screen_layout')
  call delete($HOME . '/cursor')
  let screenrc = empty($VIM_GRID_SCREENRC) ? '/etc/dotfiles/screenrc' : $VIM_GRID_SCREENRC
  let argv = ['env', 'TERM=xterm-256color', 'TERM_PROGRAM=iTerm.app', 'VIM_GRID_CHILD=cursor',
        \ 'PATH=' . $VIM_GRID_BIN . ':' . $PATH, 'screen', '-U', '-S', 'vim-cursor', '-c', screenrc]
  let buffer = term_start(argv, {'hidden': 1, 'term_rows': 28, 'term_cols': 111})
  try
    let original = 'ASCII before 日本語 right|tail'
    let edited = substitute(original, '|', 'a界|', '')
    call CheckCursor(buffer, a:split, 'normal', 'n', original, '|')
    call term_sendkeys(buffer, 'i')
    call CheckCursor(buffer, a:split, 'insert', 'i', original, '|')
    call term_sendkeys(buffer, 'a界')
    call CheckCursor(buffer, a:split, 'typed', 'i', edited, '|')
    call writefile(['PEER_OUTPUT'], peer, 'a')
    call AwaitOutput(buffer, 'PEER_OUTPUT')
    call CheckCursor(buffer, a:split, 'other pane output', 'i', edited, '|')
    call term_sendkeys(buffer, "\<Esc>")
    call CheckCursor(buffer, a:split, 'escape', 'n', edited, '界')
    call term_sendkeys(buffer, ":!echo SHELL_''OUTPUT\<CR>")
    call AwaitOutput(buffer, 'SHELL_OUTPUT')
    call term_sendkeys(buffer, "\<CR>")
    call CheckCursor(buffer, a:split, 'after shell output', 'n', edited, '界')
  finally
    call system('screen -S vim-cursor -X quit')
    call term_wait(buffer, 100)
  endtry
endfunction

try
  call ExerciseTitles()
  call ExerciseCursor('bottom')
  call ExerciseCursor('right')
  for outer in ['xterm-256color', 'xterm']
    for mode in ['ordinary', 'Screen', 'layout']
      call Exercise(mode, outer)
    endfor
  endfor
catch
  call add(v:errors, v:throwpoint . ': ' . v:exception)
endtry
if !empty(v:errors)
  call writefile(v:errors, s:report, 'a')
  cquit 1
endif
qa!
