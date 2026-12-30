"""The commands of LaTeX that formulas may use, whose names an agent's macro never takes over.

They are what KaTeX knows, without its own shorthands (`\\R`, `\\argmax`, colours), which LaTeX leaves free, and with
the few that only the terminal reads. `tests/test_math_macros.py` holds the list against KaTeX.
"""

from __future__ import annotations

__all__ = ["BUILT_IN"]

BUILT_IN: frozenset[str] = frozenset(f"\\{name}" for name in r"""
    ! " # $ % & ' ( ) , . : ; = > \ ] ^ _ ` { | } ~ AA And Bbb Bbbk Big Bigg Biggl Biggm Biggr Bigl Bigm Bigr
    Box Bumpeq Cap Colonapprox Coloneq Coloneqq Colonsim Cup DOTSB DOTSI DOTSX DeclareMathOperator
    DeclareRobustCommand Delta Diamond Doteq Downarrow Eqcolon Eqqcolon Finv Game Gamma H Huge Im Join LARGE
    LaTeX Lambda Large Leftarrow Leftrightarrow Lleftarrow Longleftarrow Longleftrightarrow Longrightarrow Lsh
    Omega Overrightarrow P Phi Pi Pr Psi Re Rightarrow Rrightarrow Rsh S Sigma Subset Supset TeX TextOrMath
    Theta Uparrow Updownarrow Upsilon Vdash Vert Vvdash Xi aa above acute aleph allowbreak alpha amalg angl
    angle angln approx approxcolon approxcoloncolon approxeq arccos arcsin arctan arg ast asymp atop backepsilon
    backprime backsim backsimeq backslash bar barwedge bcancel because begin begingroup beta beth between bf
    bgroup big bigcap bigcirc bigcup bigg biggl biggm biggr bigl bigm bigodot bigoplus bigotimes bigr bigsqcup
    bigstar bigtriangledown bigtriangleup biguplus bigvee bigwedge binom blacklozenge blacksquare blacktriangle
    blacktriangledown blacktriangleleft blacktriangleright bm bmod boldsymbol bot bottomrule bowtie boxdot boxed
    boxminus boxplus boxtimes brace brack breve bullet bumpeq c cal cancel cap cdot cdotp cdots centerdot cfrac
    char check checkmark chi choose circ circeq circlearrowleft circlearrowright circledR circledS circledast
    circledcirc circleddash clap clubsuit colon colonapprox coloncolon coloncolonapprox coloncolonequals
    coloncolonminus coloncolonsim coloneq coloneqq colonequals colonminus colonsim color colorbox complement
    cong coprod copyright cos cosh cot coth cr csc cup curlyeqprec curlyeqsucc curlyvee curlywedge
    curvearrowleft curvearrowright dag dagger daleth dashleftarrow dashrightarrow dashv dbinom dblcolon ddag
    ddagger ddddot dddot ddot ddots def deg degree delta det dfrac diagdown diagup diamond diamondsuit digamma
    dim displaystyle div divideontimes dot doteq doteqdot dotplus dots dotsb dotsc dotsi dotsm dotso dotsx
    doublebarwedge doublecap doublecup downarrow downdownarrows downharpoonleft downharpoonright edef egroup ell
    emph emptyset end endgroup enskip enspace epsilon eqcirc eqcolon eqqcolon eqref eqsim eqslantgtr eqslantless
    equalscolon equalscoloncolon equiv eta eth exists exp expandafter fallingdotseq fbox fcolorbox flat
    footnotesize forall frac frak frown futurelet gamma gcd gdef ge genfrac geq geqq geqslant gets gg ggg gggtr
    gimel global gnapprox gneq gneqq gnsim grave gt gtrapprox gtrdot gtreqless gtreqqless gtrless gtrsim
    gvertneqq hat hbar hbox hdashline heartsuit hline hom hookleftarrow hookrightarrow hphantom href hskip
    hslash hspace htmlClass htmlData htmlId htmlStyle huge iff iiint iint imath impliedby implies in
    includegraphics inf infty injlim int intercal intop iota it jmath kappa ker kern lBrace lVert label lambda
    land langle large lbrace lbrack lceil ldotp ldots le leadsto left leftarrow leftarrowtail leftharpoondown
    leftharpoonup leftleftarrows leftrightarrow leftrightarrows leftrightharpoons leftrightsquigarrow
    leftthreetimes leq leqq leqslant lessapprox lessdot lesseqgtr lesseqqgtr lessgtr lesssim let lfloor lg
    lgroup lhd lim liminf limits limsup ll llap llbracket llcorner lll llless lmoustache ln lnapprox lneq lneqq
    lnot lnsim log long longleftarrow longleftrightarrow longmapsto longrightarrow looparrowleft looparrowright
    lor lozenge lparen lq lrcorner lt ltimes lvert lvertneqq maltese mapsfrom mapsto mathbb mathbf mathbin
    mathcal mathchoice mathclap mathclose mathellipsis mathfrak mathinner mathit mathllap mathnormal mathop
    mathopen mathord mathpunct mathreflectbox mathrel mathring mathrlap mathrm mathscr mathsf mathsfit
    mathsterling mathstrut mathtt max mbox measuredangle medspace mho mid middle midrule min minuscolon
    minuscoloncolon minuso mkern mod models mp mskip mu multimap nLeftarrow nLeftrightarrow nRightarrow nVDash
    nVdash nabla natural ncong ne nearrow neg negmedspace negthickspace negthinspace neq newcommand
    newenvironment newline nexists ngeq ngeqq ngeqslant ngtr ni nleftarrow nleftrightarrow nleq nleqq nleqslant
    nless nmid nobreak nobreakspace noexpand nolimits nonumber normalsize not notag notin notni nparallel nprec
    npreceq nrightarrow nshortmid nshortparallel nsim nsubseteq nsubseteqq nsucc nsucceq nsupseteq nsupseteqq
    ntriangleleft ntrianglelefteq ntriangleright ntrianglerighteq nu nvDash nvdash nwarrow odot oiiint oiint
    oint omega omicron ominus operatorname operatornamewithlimits oplus ordinarycolon oslash otimes over
    overbrace overbracket overgroup overleftarrow overleftharpoon overleftrightarrow overline overlinesegment
    overrightarrow overrightharpoon overset owns parallel partial perp phantom phase phi pi pitchfork pm pmb
    pmod pod pounds prec precapprox preccurlyeq preceq precnapprox precneqq precnsim precsim prime prod projlim
    propto providecommand psi qed qquad quad r rBrace rVert raisebox rangle ratio rbrace rbrack rceil ref
    reflectbox relax renewcommand restriction rfloor rgroup rhd rho right rightarrow rightarrowtail
    rightharpoondown rightharpoonup rightleftarrows rightleftharpoons rightrightarrows rightsquigarrow
    rightthreetimes risingdotseq rlap rm rmoustache rparen rq rrbracket rtimes rule rvert scriptscriptstyle
    scriptsize scriptstyle searrow sec setminus sf sharp shortmid shortparallel sigma sim simcolon simcoloncolon
    simeq sin sinh sixptsize small smallfrown smallint smallsetminus smallsmile smash smile space spadesuit
    sphericalangle sqcap sqcup sqrt sqsubset sqsubseteq sqsupset sqsupseteq square stackrel star strut subset
    subseteq subseteqq subsetneq subsetneqq substack succ succapprox succcurlyeq succeq succnapprox succneqq
    succnsim succsim sum sup supset supseteq supseteqq supsetneq supsetneqq surd swarrow tag tan tanh tau tbinom
    text textbf textcircled textcolor textcopyright textit textmd textnormal textregistered textrm textsf
    textstyle texttt textup tfrac therefore theta thickapprox thicksim thickspace thinspace tilde times tiny
    tmspace to top toprule triangle triangledown triangleleft trianglelefteq triangleq triangleright
    trianglerighteq tt twoheadleftarrow twoheadrightarrow u ulcorner underbar underbrace underbracket undergroup
    underleftarrow underleftrightarrow underline underlinesegment underrightarrow underset unlhd unrhd uparrow
    updownarrow upharpoonleft upharpoonright uplus upsilon upuparrows urcorner url utilde v vDash varDelta
    varGamma varLambda varOmega varPhi varPi varPsi varSigma varTheta varUpsilon varXi varepsilon varinjlim
    varkappa varliminf varlimsup varnothing varphi varpi varprojlim varpropto varrho varsigma varsubsetneq
    varsubsetneqq varsupsetneq varsupsetneqq vartheta vartriangle vartriangleleft vartriangleright varvdots
    vcentcolon vcenter vdash vdots vec vee veebar verb vert vphantom wedge widecheck widehat widetilde wp wr
    xLeftarrow xLeftrightarrow xRightarrow xcancel xdef xhookleftarrow xhookrightarrow xi xleftarrow
    xleftequilibrium xleftharpoondown xleftharpoonup xleftrightarrow xleftrightharpoons xlongequal xmapsto
    xrightarrow xrightequilibrium xrightharpoondown xrightharpoonup xrightleftarrows xrightleftharpoons xtofrom
    xtwoheadleftarrow xtwoheadrightarrow yen zeta
""".split())
