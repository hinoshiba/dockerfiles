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
          \ 'tree': &filetype, 'expanded': search('子ども.txt', 'nw')})], $HOME . '/expected')
  endfunction
  autocmd VimEnter * call timer_start(200, function('CaptureCells'))
  nnoremap <silent> Q :call timer_start(30, function('CaptureCells'))<CR>
  finish
endif

set encoding=utf-8 columns=120 lines=45
let s:report = $HOME . '/report'
call writefile([], s:report)

function! ActualCells(buffer, row)
  let cells = {}
  let column = 1
  for cell in term_scrape(a:buffer, a:row)
    if !empty(cell.chars) && cell.chars !=# ' '
      let cells[column] = cell.chars
    endif
    let column += cell.width
  endfor
  return cells
endfunction

function! CheckGrid(buffer, label, term, columns, expanded, initial)
  let file = $HOME . '/expected'
  if !a:initial
    call delete(file)
    call term_sendkeys(a:buffer, 'Q')
  endif
  for unused in range(100)
    call term_wait(a:buffer, 30)
    if filereadable(file) | break | endif
  endfor
  if !filereadable(file) | throw a:label . ': inner Vim did not answer' | endif
  let expected = json_decode(readfile(file)[0])
  call delete(file)
  call assert_equal(a:columns, expected.columns, a:label)
  call assert_equal('nerdtree', expected.tree, a:label)
  call assert_equal(a:term, expected.term, a:label)
  call assert_equal(a:expanded, expected.expanded > 0, a:label)
  if a:term ==# 'screen-256color'
    call assert_match('\[NERD_tree_tab_[0-9]\+\]', term_getline(a:buffer, len(expected.rows)+1), a:label . ' title')
  endif
  let mismatches = 0
  for row in range(1, len(expected.rows))
    let observed = ActualCells(a:buffer, row)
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

function! Exercise(screen, outer)
  let vimrc = empty($VIM_GRID_VIMRC) ? '/etc/dotfiles/vimrc' : $VIM_GRID_VIMRC
  let argv = ['vim', '-Nu', vimrc, '-N', '-n', '-i', 'NONE', $HOME . '/tree/editor.txt', '-S', $VIM_GRID_SCRIPT]
  if a:screen
    let screenrc = empty($VIM_GRID_SCREENRC) ? '/etc/dotfiles/screenrc' : $VIM_GRID_SCREENRC
    let argv = ['screen', '-U', '-S', 'vim-grid', '-c', screenrc] + argv
  endif
  let argv = ['env', 'TERM=' . a:outer, 'TERM_PROGRAM=iTerm.app', 'VIM_GRID_CHILD=1'] + argv
  let buffer = term_start(argv, {'hidden': 1, 'term_rows': 28, 'term_cols': 91})
  let label = (a:screen ? 'Screen/' : 'ordinary/') . a:outer
  let inner = a:screen ? 'screen-256color' : a:outer
  try
    call term_wait(buffer, 750)
    call CheckGrid(buffer, label . ' open', inner, 91, 0, 1)
    call term_sendkeys(buffer, "/aaa-親-dir\<CR>\<CR>")
    call term_wait(buffer, 150)
    call CheckGrid(buffer, label . ' expanded', inner, 91, 1, 0)
    for [height, width] in [[22, 69], [30, 100]]
      call term_setsize(buffer, height, width)
      call term_wait(buffer, 150)
      call CheckGrid(buffer, label . ' resize', inner, width, 1, 0)
    endfor
    call term_sendkeys(buffer, ":redraw!\<CR>")
    call term_wait(buffer, 100)
    call CheckGrid(buffer, label . ' redraw', inner, 100, 1, 0)
  finally
    if a:screen
      call system('screen -S vim-grid -X quit')
    else
      call term_sendkeys(buffer, ":qa!\<CR>")
    endif
    call term_wait(buffer, 100)
  endtry
endfunction

try
  for outer in ['xterm-256color', 'xterm']
    call Exercise(0, outer)
    call Exercise(1, outer)
  endfor
catch
  call add(v:errors, v:throwpoint . ': ' . v:exception)
endtry
if !empty(v:errors)
  call writefile(v:errors, s:report, 'a')
  cquit 1
endif
qa!
