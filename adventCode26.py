# Day 2:

# First Part:
a = "obbvb" # the program.
b = "roygbv" # Main symbol
i = 0
mark = 0
while i < len(a):
    if a[i] == b[mark % len(b)]:
        if a[i] == 'v':
            mark += 6
        print(b[mark % len(b)])
        i += 1

        if i == len(a):
            break
    mark += 1


print(mark)



