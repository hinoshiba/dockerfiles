" Run by tests/screen-vim-grid.sh. The nested Vim records the cells it intends
" to display. The outer Vim uses libvterm to render the actual PTY output.
if !empty($VIM_GRID_CHILD)
  execute 'NERDTree' fnameescape($HOME . '/tree')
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
          \ 'tree': &filetype, 'expanded': search('子ども.txt', 'nw')})], $HOME . '/expected.tmp')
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

function! CheckGrid(buffer, label, term, columns, expanded, initial, split)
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
  let mismatches = 0
  for row in range(1, len(expected.rows))
    let observed = ActualCells(a:buffer, row, expected.columns)
    call assert_equal(-1, stridx(term_getline(a:buffer, row), '^[k['), a:label . ' raw title')
    if observed !=# expected.rows[row - 1]
      let mismatches += 1
      if mismatches == 1
        call add(v:errors, printf('%s row %d differs: %s', a:label, row, term_getline(a:buffer, row)))
      endif
    endif
  endfor
  call writefile([printf('%s: %d rows, %d differing', a:label, len(expected.rows), mismatches)], s:report, 'a')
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

try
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
