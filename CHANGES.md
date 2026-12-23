# Kya kya theek hua

QA report aur security report ki problems, aur naye code review mein mile bugs. Har fix ke saath test hai, jahan test ho sakta tha.

## Live karne se pehle ye jaan lein

- **Sabko ek baar dobara login karna hoga.** Purane login sessions band ho jayenge.
- **Login ab 1 din chalta hai**, pehle 7 din tha. `SESSION_DAYS` se badal sakte hain.
- **Delete sirf admin kar sakta hai.** Delete par customer ka data mit jata hai, lekin history rehti hai.
- **2-step login (2FA) bana diya hai, lekin band hai.** Admin aur reviewer ke liye chalu karein. Command README mein hai.
- **Database apne aap update hoga.** Purana data rahega. Phir bhi pehle backup lein.

## Email bhejna

| Problem | Ab |
|---|---|
| Sender name ki trick se reply dusron ko bhi jata tha | Reply sirf ek address par jata hai |
| Do click ya do log Approve karein to do email jati thi | Sirf ek email jati hai |
| Sent folder ki copy fail ho to email dobara jati thi | Email ek hi baar jati hai |
| Bheji hui ticket Reject karke dobara bheji ja sakti thi, ya badli ja sakti thi | Bheji hui reply lock hai |
| Reply khali karke Approve karo to purana draft jata tha | Kuch nahi jata, error dikhta hai |
| Comma wale naam ya lambe Message-ID par reply galat jati ya fail hoti thi | Sahi chalti hai |
| Port 465 ki setting par email nahi jati thi | Chalti hai |
| Mail server ki pehchaan check nahi hoti thi | Password dene se pehle check hoti hai |

## Email aana

| Problem | Ab |
|---|---|
| Ajeeb encoding wali emails ka ticket nahi banta tha | Har email ka ticket banta hai |
| Reply-To ignore hota tha | Reply sahi customer ko jati hai, aur reviewer ko note dikhta hai |
| Attachment ka pata nahi chalta tha | File ka naam dikhta hai. File Titan mein khulegi. |
| HTML emails gandi dikhti thi | Saaf text dikhta hai |
| Nakli sender ka pata nahi chalta tha | Warning dikhti hai |
| Do mailbox checker ek saath chalte the | Ab ek hi hai. `scripts/poll_imap.py` hata diya. |
| Webhook secret na ho to koi bhi ticket bana sakta tha | Secret ke bina webhook band rehta hai |
| Bahut badi ya bahut zyada emails se AI ka kharcha badhta tha | Limit lagi hai. Email phir bhi save hoti hai. |

## Naya: Mailbox page

Dashboard mein upar **Mailbox** button hai. Titan inbox ki pichle 7 din ki emails dikhti hain.

- Har email par **Read** ya **Unread** likha hai, jaisa Titan mein hai.
- Har email par **In app** ya **Not in app** likha hai. Jo nahi aayi, use ek button se app mein la sakte hain.
- **Mark unread** se read email phir unread ho jati hai. App use dobara read nahi karti.
- Spam folder mein kitni emails hain, ye bhi dikhta hai. App spam folder nahi padhti.
- Koi Titan mein email pehle khol le to app use khud nahi uthati. Ab wo yahan "Not in app" mein dikhegi.

## Naya: automatic emails aur AI retry

- Shopify order alert, bank confirmation, ads jaisi emails ab **No reply needed** mein jati hain. Unka draft nahi banta, aur galti se reply nahi ja sakti.
- AI kisi customer ki email galti se wahan daal de, to **Write a reply with AI** dabayein.
- Kisi bhi khuli ticket ko aap khud bhi **No reply needed** kar sakte hain.
- AI fail ho to app khud dobara try karti hai: 2 minute, 15 minute aur 1 ghante baad.
- App restart hone par pichle 7 din ki failed tickets bhi dobara try hoti hain.
- Emails mein lambi khali jagah ab nahi dikhti.

## Login aur security

- Galat password ki limit: 15 minute mein 5 baar.
- Login token database mein hash ho kar save hota hai. Password badalne par purane login band ho jate hain.
- Browser protection headers lage hain. Bahar ki website se koi script load nahi hoti.
- Logs mein customer ka poora email address nahi aata.
- `/health` ab database ya mailbox band hone par error deta hai, aur settings nahi dikhata.

## AI

- Customer ki email AI ke liye sirf data hai, order nahi.
- Draft mein bahar ka link, policy se alag time ya amount, discount, ya "refund ho gaya" jaisi baat ho to reviewer ko warning dikhti hai.
- AI ko shak ho to confidence kam dikhta hai. Pehle 0 bhi 90% dikhta tha.
- AI service band ho to ek step zyada se zyada 1 minute rukta hai, aur nayi emails nahi rukti.

## Dashboard

- Bina save kiya hua text ab nahi udta.
- Total aur search sab tickets par chalte hain, sirf 300 par nahi.
- Phone par bhi theek chalta hai, aur keyboard se bhi.
- Test mode chalu ho ya email aana band ho, to upar patti dikhti hai.

## Naye review mein mile bugs (reports mein nahi the)

1. `DRY_RUN=true` likhne par bhi asli email chali jati thi. Ab sirf `0` par jati hai.
2. Mail server connection band karte waqt error de to email dobara jati thi.
3. "Sent Items" jaise folder naam par Sent copy save nahi hoti thi.
4. AI chal raha ho aur reviewer edit save kare, to AI us edit ko mita deta tha.
5. App bhejte waqt band ho jaye to pata nahi chalta tha ki email gayi ya nahi. Ab ticket par saaf note aata hai, aur email khud dobara nahi jati.
6. Database slow ho to poori app ruk sakti thi.
7. Apne computer par app chalane se live site ki emails wahan chali jati thi. Ab local par ye band rehta hai.
8. Bina Message-ID wali email kabhi kabhi purani email samajh kar chhoot sakti thi.
9. AI galat format mein jawab de to app error deti thi, dusra model try nahi karti thi.
10. Dashboard har 5 second mein 300 emails ka poora text mangwata tha. Ab sirf list aati hai.

## Live site ki doosri jaanch ke baad

- Aapne reply likh kar save kiya ho, to line mein khara AI usay kabhi nahi mitata.
- Ticket delete karne par customer ka email address history se bhi hat jata hai. Pehle delete hui tickets bhi deploy par saaf hongi.
- Koi aur ghalat password daal kar aapka login band nahi kar sakta, agar aap us browser se pehle login kar chuke hain. Bilkul naye browser par attack ke dauran 15 minute rukna par sakta hai.
- Ticket par email likhne ki asli date aur time dikhta hai. Purani tickets par nahi dikhega, kyunki wo save nahi hua tha.
- Usi customer ki doosri tickets ke link ticket ke andar dikhte hain.
- List mein har ticket ka status rang ke sath dikhta hai (Pending, Sent, Failed).
- Phone par buttons bade hain.

## Emails khud sort hona

- Har customer email khud ek group mein jati hai: Inquiry, Refund, Return ya Customer issues (kharab, ghalat, late ya gum item, aur shikayat).
- List ke upar har group ka button hai. Number batata hai ke kitni tickets ka jawab baqi hai.
- AI ghalat group chune to ticket ke andar "Group" se badal sakte hain.
- Group pehle dikhta hai, draft us ke thori der baad.
- App Titan mein kisi email ko khud "read" nahi karti. Jo aap ne nahi kholi, wo unread rehti hai, taake aap Titan mein bhi check kar sakein. Us ka ticket phir bhi sirf ek hi banta hai.
- AI ek sath 4 emails par kaam karta hai (pehle 2), aur atak jaye to jaldi doosra model try karta hai.

## Emails jaldi aana, speed aur search

- App ab har 15 second mein Titan check karti hai. Fly ki koi purani setting (`ENABLE_POLLER=0`) ab isay band nahi kar sakti.
- Titan mein bohat purani unread emails hon, to bhi nayi email pehle aati hai.
- Email aap Titan mein pehle khol lein, to bhi app us ka ticket banati hai (agar app chal rahi ho).
- App Titan mein har dafa naya login nahi karti, isliye block hone ka khatra kam hai.
- Database ke connection dobara istemal hote hain, isliye har page pehle se jaldi khulta hai.
- Ticket aur filter par click karte hi pehle se load hui cheez foran dikhti hai.
- "Refresh" button list bhi naya karta hai aur Titan bhi foran check karta hai. List khud bhi har 6 second mein nayi hoti hai.
- Search mein chun sakte hain: customer, order number, ya ticket ID. From aur To date bhi laga sakte hain.
- List mein ab email likhne ki date dikhti hai.

## Email na jane ki problem

- Titan login se mana kare to ticket par Titan ka asli jawab dikhta hai, number ke sath. Pehle har dafa "password refused" likha aata tha, chahe wajah kuch aur ho.
- Password copy karte waqt aage peeche space ya quotes aa jayein to app unhein khud hata deti hai.
- Naye emails na aa rahe hon to dashboard ki patti par wajah bhi likhi hoti hai.
- Titan baar baar login se mana kare to app 15 minute ruk kar koshish karti hai, taake Titan block na kare.
- "Write a reply with AI" dabane ke baad AI fail ho jaye, to dobara koshish mein bhi reply hi banta hai.
- `/health` ab mailbox ka haal alag batata hai: ok, checking, off ya error.

## Deploy

- Docker ab root user par nahi chalta, aur sab package versions fix hain.
- `python -m app.manage` se user banaye ja sakte hain. Pehle koi tareeka nahi tha.
- `start_all.ps1` kisi bhi folder se chalta hai.
- App ke tests ab live database ko haath nahi lagate.
- GitHub par code daalne par tests khud chalenge (`.github/workflows/ci.yml`).
- `tickets.db` aur `venv` is zip mein nahi hain.

## Kya test nahi hua

- Asli Gemini AI aur asli Titan mailbox. Tests mein dono nakli the.
- Live site. Naya code abhi wahan nahi hai.
