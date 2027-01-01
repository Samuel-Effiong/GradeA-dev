"""Names that are also words (ai_processor/chat_privacy.py).

Built 2027-01-01 from 26,000 first and last names of 30 countries and an English
dictionary of 104,000 words: a name that is also a word is in one of these
groups, or was left out by hand because the word is rare in a class (jack,
martin). In each group a name counts beside the student's other name; what else
counts is said there.

Sources. Both are public lists, and neither is in this repository.

Names: Faker 40.83.0, Copyright (c) 2012 Daniele Faraglia, MIT License.

Words: the American English list of SCOWL (Spell Checker Oriented Word Lists),
as packaged by Ubuntu (wamerican 2020.12.07). Its notice:

  The collective work is Copyright 2000-2011 by Kevin Atkinson as well
  as any of the copyrights mentioned below:

  Copyright 2000-2011 by Kevin Atkinson

  Permission to use, copy, modify, distribute and sell these word
  lists, the associated scripts, the output created from the scripts,
  and its documentation for any purpose is hereby granted without fee,
  provided that the above copyright notice appears in all copies and
  that both that copyright notice and this permission notice appear in
  supporting documentation. Kevin Atkinson makes no representations
  about the suitability of this array for any purpose. It is provided
  "as is" without express or implied warranty.

The others it names are in /usr/share/doc/wamerican/copyright of that package.
"""

#: Words of almost every sentence. Also a whole cell, and "An's".
FUNCTION_WORDS = frozenset(
    "a ah am an and any are as at be been but by can do else even ever for from"
    " get go had has he hence her here him his how if into is it its la let me my"
    " nor not of oh or our per see she so some than that the their them then there"
    " they this to too us was we were what when where who why with you your".split()
)

#: Of those, the ones whose "'s" is "is" or "us" ("He's late").
CONTRACTED = frozenset(
    "he here how it let she that there what when where who why".split()
)

#: Dates, languages, subjects, and the words of headings and table cells. They
#: have a capital in ordinary text, so nothing else counts.
CAPITALIZED_WORDS = frozenset(
    "all american answer answers april arabic art arts august autumn band basic"
    " best better biology bloom book books british chapter chemistry chinese class"
    " course day days december drama early english essay exam fair fall false"
    " february first french friday general geography german good grade grades"
    " greek gym high history in irish italian january japanese july june key"
    " korean large last late latin law less lesson little long low lowest major"
    " march math may means middle minor monday more most music new next night no"
    " none noon november october off old on one open other out over page pages"
    " paper papers part poetry point points project question quiz read reading"
    " real reason right roman saturday science score scots section september short"
    " small spanish spring strong student summer summers sun sunday sure teacher"
    " term test three thursday topic total true tuesday two unit up vietnamese"
    " weak wednesday weeks well welsh winter winters word words work write writing"
    " yes young".split()
)

#: Words that can head a column or a line ("Mark: 18/20"). Also where a
#: capital inside a sentence, or "Mark's", says it is a name.
LABEL_WORDS = frozenset(
    "angle bias blank borders bounds case cases cash counts craft field fields"
    " keys laws manual mark marks numbers power powers price rate room root rounds"
    " sales sample scales sheets shorter strain street tally".split()
)

#: The rest. As above, and also a whole cell, and a line that opens "Will: 46".
EVERYDAY_WORDS = frozenset(
    "ace add admiral agate age aim ale almond alpha alto amber amble amigo among"
    " angel angelic antic apple arch ascension atlas aura author azalea baa babe"
    " baby back backer bacon bail baker bale ball ban banks baptist barb barber"
    " bare barer barker barn baron barrows basil bass bath battle beach bean beans"
    " bear beard bee beer bell bender bent berg berry bigot bilge bill binder bins"
    " birch bird birdie bishop bitten black blaze blessing bliss block blossom"
    " blot blue blunt bond boner bones boon bore borer boss brain branch brands"
    " brandy bravo brick bridge bridges bright brink brook brown browning brunet"
    " bull bunk burden burns bush butch butcher cadence cam camps canal canals"
    " candy canning cannon cant canyon cap caprice captain car carpenter carrion"
    " carry castle chamberlain champ champion chance chancy chapel char charity"
    " chase chastity cherish cherry child children chin china chip church cinnamon"
    " cis clay clear cleave cliff cloud colas colon colonel combs comer comfort"
    " commodore company con constable contractor convey cook cooper cop coral cord"
    " cos council courtier cousin cousins cox crab crane creed cross crystal curry"
    " dam dancer dare dark darling dash date dawn deacon dean dear deep deforest"
    " delta destiny diamond dimple diver divine doc dock doctor dodo doll dollar"
    " dot dove downs drew dries drum duke dung dusty eagle earl earnest ebb echo"
    " ed edit elder emit era essence ether eve fairy faith falcon fan fancy farmer"
    " fate fed fee feline fem fern ferry finis fish fleet flood floor flora"
    " flowers font foot ford forest forum fount fox franc frank freely fresh"
    " friend frost fry fuller gates gauge gem gene genesis ginger glass glasses"
    " glazier glen gold golden gore gorge governor grace grant graves gray green"
    " grey grim grit gross grove guard gun gust guy hall halls ham hand handy hare"
    " harm harmony harsh hasty haven hawk hay hearty heaven herb herd hero heron"
    " hill hills ho holder holly home homes honey honing hood hook hooks hope horn"
    " house hung hunt hunter icy immaculate infant innocent ion iris ivory jail"
    " jet jewel job journey joy judge junior junk justice karma kick kidney killer"
    " king knight lad lady lake lamb lark lassie lawless lawyer laze leafy lean"
    " leaner legend lemma lemon len liberty lie light lim limo line link lion lips"
    " lone looney loot lord lore lot love loving lower loyal lucid luck lucky lute"
    " lyric ma mad made madrigal mads magic magnolia male mall mallet mambo man"
    " mane manly mans mare mares marine marry marsh marshal marvel mason master"
    " mate mats max maxim maxima mayoral meadow meadows media medic melody"
    " merchant mercy merrily merry mesa messiah meta metro mile miles mills min"
    " miner miracle misty monk monks moody moon morrow moss mountain mule nacho"
    " nail newt noble north nova novella oak octave odd olive opal oral orange"
    " orchard ova pace palazzo palm pan pant par parent park parks parley pastor"
    " patience paw peace peacock pearl pearly peer penny peoples pepper petty pi"
    " pier pike pink player plaza pleas pleasant pond ponder pony pool pop pope"
    " poppy porter post pound precious press priest prince princess proctor"
    " prosper prudence purity queen quick quill rafter raid rails rain raven ray"
    " reader red redden reed reign rice rich riddle ridge ring river rivers roar"
    " rob robin rock rocks rocky rod roll rose rosy rout royal ruby ruddy runner"
    " rush rust rusty rut sad safari saga sage said saint salmon salt sand sandal"
    " sandy sane sang sans savage savanna scarlet self serenity sergeant server"
    " seven sever shade sharp sheikh shepherd sheriff shields shin shine shore"
    " side silk silver sim sin sincere sine sing singer singleton sister skip"
    " skipper sky smart snow sol sole son song sonny sparks spears speed spies"
    " squire stack stag staples star stark steer steward stone storm stormy story"
    " strand sue sunder sung sunny sunshine supple swan sweet swift swords tab"
    " tailor tan tank tea temple theta ties tiger tilde till tin tiny tome toms"
    " tone toner tore torrent torrents tower towers toy trace treasure trinity"
    " unique unknown unnamed urban van velvet vernal vi vial victor victory vigil"
    " villa viola viva wade wage wall walls wan war ward warmer warrior wars wash"
    " waters way weaver west white widen wilder will willow wills wind windy wing"
    " winner wise wolf won wood woods woody worth writer".split()
)

ALL_WORDS = FUNCTION_WORDS | CAPITALIZED_WORDS | LABEL_WORDS | EVERYDAY_WORDS
